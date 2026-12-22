# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2025 Valory AG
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

"""Unit tests for operate/services/agent_assets.py."""

import hashlib
import json
import sys
import typing as t
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from operate.constants import RC_BUILD_MARKER
from operate.exceptions import (
    AgentReleaseLookupError,
    ServicePackageDownloadError,
    ServicePackageNotAllowedError,
)
from operate.services.agent_assets import (
    AgentAssetManager,
    AgentRelease,
    accepts_prereleases,
    check_agent_release,
    clear_release_metadata_cache,
)

VALID_RELEASE_DATA = {
    "assets": [
        {
            "name": "agent.zip",
            "digest": "sha256:abc123",
            "browser_download_url": "https://example.com/agent.zip",
        }
    ]
}

SERVICE_CONFIG = {
    "agent_release": {
        "is_aea": True,
        "repository": {
            "owner": "valory-xyz",
            "name": "trader",
            "version": "v0.40.7",
        },
    }
}


class TestGetUrlAndHash:
    """Tests for AgentRelease.get_url_and_hash."""

    def _make_release(self) -> AgentRelease:
        return AgentRelease(
            owner="valory-xyz", repo="trader", release="v0.40.7", is_aea=True
        )

    @patch("operate.services.agent_assets.requests.get")
    def test_200_with_assets(self, mock_get: MagicMock) -> None:
        """200 response with valid assets list returns (url, hash)."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = VALID_RELEASE_DATA
        mock_response.raise_for_status.return_value = None
        mock_response.text = json.dumps(VALID_RELEASE_DATA)
        mock_get.return_value = mock_response

        release = self._make_release()
        url, file_hash = release.get_url_and_hash("agent.zip")

        assert url == "https://example.com/agent.zip"
        assert file_hash == "sha256:abc123"

    @patch("operate.services.agent_assets.requests.get")
    def test_403_raises_http_error(self, mock_get: MagicMock) -> None:
        """403 response raises requests.HTTPError, not KeyError."""
        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.raise_for_status.side_effect = requests.HTTPError(
            "403 rate limited", response=mock_response
        )
        mock_get.return_value = mock_response

        release = self._make_release()
        with pytest.raises(requests.HTTPError):
            release.get_url_and_hash("agent.zip")

    @patch("operate.services.agent_assets.requests.get")
    def test_200_missing_assets_key(self, mock_get: MagicMock) -> None:
        """200 with missing 'assets' key raises ValueError with status info."""
        malformed_body = {"message": "Not Found"}
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = malformed_body
        mock_response.raise_for_status.return_value = None
        mock_response.text = json.dumps(malformed_body)
        mock_get.return_value = mock_response

        release = self._make_release()
        with pytest.raises(ValueError, match="missing 'assets' key"):
            release.get_url_and_hash("agent.zip")

    @patch("operate.services.agent_assets.requests.get")
    def test_cache_hit(self, mock_get: MagicMock) -> None:
        """Second call with same (owner, repo, release) uses cache."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = VALID_RELEASE_DATA
        mock_response.raise_for_status.return_value = None
        mock_response.text = json.dumps(VALID_RELEASE_DATA)
        mock_get.return_value = mock_response

        release = self._make_release()
        release.get_url_and_hash("agent.zip")
        release.get_url_and_hash("agent.zip")

        assert mock_get.call_count == 1


class TestUpdateAgentReleaseAsset:
    """Tests for AgentAssetManager.update_agent_release_asset sidecar writes."""

    @patch.object(AgentAssetManager, "download_file")
    def test_sidecar_written_on_download(
        self, mock_download: MagicMock, tmp_path: Path
    ) -> None:
        """After a successful download, the .sha256 sidecar is written."""
        target_path = tmp_path / "agent.zip"
        sidecar_path = tmp_path / "agent.zip.sha256"
        fake_content = b"fake zip content"

        release = AgentRelease(
            owner="valory-xyz", repo="trader", release="v0.40.7", is_aea=True
        )

        def fake_download(url: str, save_path: Path) -> None:
            save_path.write_bytes(fake_content)

        mock_download.side_effect = fake_download

        # Pre-compute the hash of fake_content so we can pass it as the
        # "remote" hash and let get_local_file_sha256 run for real.
        # Using distinct values (real hash vs a constant) proves the
        # sidecar records the verified hash, not an arbitrary value.
        expected_hash = "sha256:" + hashlib.sha256(fake_content).hexdigest()

        with patch.object(
            release,
            "get_url_and_hash",
            return_value=("https://example.com/agent.zip", expected_hash),
        ):
            AgentAssetManager.update_agent_release_asset(
                target_path=target_path,
                agent_release_asset_name="agent.zip",
                target_filename="agent.zip",
                agent_release=release,
            )

        assert target_path.exists()
        assert sidecar_path.exists()
        assert json.loads(sidecar_path.read_text(encoding="utf-8")) == {
            "release": "v0.40.7",
            "sha256": expected_hash,
        }

    @patch.object(AgentAssetManager, "get_local_file_sha256")
    def test_sidecar_written_on_hash_match(
        self, mock_sha256: MagicMock, tmp_path: Path
    ) -> None:
        """When hash already matches (early exit), sidecar is still written."""
        target_path = tmp_path / "agent.zip"
        target_path.write_bytes(b"existing zip")
        sidecar_path = tmp_path / "agent.zip.sha256"

        release = AgentRelease(
            owner="valory-xyz", repo="trader", release="v0.40.7", is_aea=True
        )

        with patch.object(
            release,
            "get_url_and_hash",
            return_value=("https://example.com/agent.zip", "sha256:abc123"),
        ):
            mock_sha256.return_value = "sha256:abc123"

            AgentAssetManager.update_agent_release_asset(
                target_path=target_path,
                agent_release_asset_name="agent.zip",
                target_filename="agent.zip",
                agent_release=release,
            )

        assert sidecar_path.exists()
        assert json.loads(sidecar_path.read_text(encoding="utf-8")) == {
            "release": "v0.40.7",
            "sha256": "sha256:abc123",
        }


class TestGetAgentCodePathFallback:
    """Tests for AgentAssetManager.get_agent_code_path offline fallback."""

    def _setup_service_dir(self, tmp_path: Path) -> Path:
        """Create a minimal service dir with config.json."""
        service_dir = tmp_path / "service"
        service_dir.mkdir()
        config_path = service_dir / "config.json"
        config_path.write_text(json.dumps(SERVICE_CONFIG))
        return service_dir

    @patch.object(AgentAssetManager, "update_agent_release_asset")
    def test_fallback_valid_sidecar(
        self, mock_update: MagicMock, tmp_path: Path
    ) -> None:
        """Fallback succeeds when zip and valid sidecar exist."""
        service_dir = self._setup_service_dir(tmp_path)
        agent_cache = service_dir / "agent_cache"
        agent_cache.mkdir()
        zip_path = agent_cache / "agent.zip"
        zip_path.write_bytes(b"valid zip content")
        sidecar_path = agent_cache / "agent.zip.sha256"

        # Write the correct hash
        real_hash = AgentAssetManager.get_local_file_sha256(zip_path)
        sidecar_path.write_text(
            json.dumps({"release": "v0.40.7", "sha256": real_hash}), encoding="utf-8"
        )

        mock_update.side_effect = requests.ConnectionError("network down")

        result = AgentAssetManager.get_agent_code_path(service_dir)
        assert result == str(zip_path)

    @patch.object(AgentAssetManager, "update_agent_release_asset")
    def test_fallback_no_zip(self, mock_update: MagicMock, tmp_path: Path) -> None:
        """Fallback re-raises original RequestException when no cached zip exists."""
        service_dir = self._setup_service_dir(tmp_path)

        mock_update.side_effect = requests.ConnectionError("network down")

        with pytest.raises(requests.ConnectionError):
            AgentAssetManager.get_agent_code_path(service_dir)

    @patch.object(AgentAssetManager, "update_agent_release_asset")
    def test_fallback_no_sidecar(self, mock_update: MagicMock, tmp_path: Path) -> None:
        """Fallback re-raises original RequestException when sidecar is absent."""
        service_dir = self._setup_service_dir(tmp_path)
        agent_cache = service_dir / "agent_cache"
        agent_cache.mkdir()
        zip_path = agent_cache / "agent.zip"
        zip_path.write_bytes(b"some content")

        mock_update.side_effect = requests.ConnectionError("network down")

        with pytest.raises(requests.ConnectionError):
            AgentAssetManager.get_agent_code_path(service_dir)

    @patch.object(AgentAssetManager, "update_agent_release_asset")
    def test_fallback_hash_mismatch(
        self, mock_update: MagicMock, tmp_path: Path
    ) -> None:
        """Fallback re-raises original RequestException when sidecar hash doesn't match."""
        service_dir = self._setup_service_dir(tmp_path)
        agent_cache = service_dir / "agent_cache"
        agent_cache.mkdir()
        zip_path = agent_cache / "agent.zip"
        zip_path.write_bytes(b"some content")
        sidecar_path = agent_cache / "agent.zip.sha256"
        sidecar_path.write_text(
            json.dumps({"release": "v0.40.7", "sha256": "sha256:wrong_hash"}),
            encoding="utf-8",
        )

        mock_update.side_effect = requests.ConnectionError("network down")

        with pytest.raises(requests.ConnectionError):
            AgentAssetManager.get_agent_code_path(service_dir)


class TestSidecarWriteFailures:
    """Tests for tolerating .sha256 sidecar I/O failures."""

    @staticmethod
    def _readonly_sidecar_write(original: Any) -> Any:
        """Patch Path.write_text so only sidecar writes fail."""

        def _write(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self.name.endswith(".sha256"):
                raise OSError(30, "Read-only file system")
            return original(self, *args, **kwargs)

        return _write

    @patch.object(AgentAssetManager, "get_local_file_sha256")
    def test_hash_match_survives_sidecar_oserror(
        self, mock_sha256: MagicMock, tmp_path: Path
    ) -> None:
        """An unwritable sidecar must not fail the already-up-to-date fast path."""
        target_path = tmp_path / "agent.zip"
        target_path.write_bytes(b"already current")
        mock_sha256.return_value = "sha256:abc123"

        release = AgentRelease(
            owner="valory-xyz", repo="trader", release="v0.40.7", is_aea=True
        )

        with (
            patch.object(
                release,
                "get_url_and_hash",
                return_value=("https://example.com/agent.zip", "sha256:abc123"),
            ),
            patch.object(
                Path, "write_text", self._readonly_sidecar_write(Path.write_text)
            ),
        ):
            AgentAssetManager.update_agent_release_asset(
                target_path=target_path,
                agent_release_asset_name="agent.zip",
                target_filename="agent.zip",
                agent_release=release,
            )

        assert target_path.read_bytes() == b"already current"


class TestGetAgentRunnerPathFallback:
    """Tests for the offline fallback on the agent runner binary."""

    def _setup_service_dir(self, tmp_path: Path) -> Path:
        """Create a minimal service dir with config.json."""
        service_dir = tmp_path / "service"
        service_dir.mkdir()
        (service_dir / "config.json").write_text(json.dumps(SERVICE_CONFIG))
        return service_dir

    @patch.object(AgentAssetManager, "update_agent_release_asset")
    def test_runner_fallback_valid_sidecar(
        self, mock_update: MagicMock, tmp_path: Path
    ) -> None:
        """A 403 with a sidecar-verified cached binary returns the cached path."""
        service_dir = self._setup_service_dir(tmp_path)
        runner_name = AgentAssetManager.get_agent_runner_executable_name()
        runner_path = service_dir / runner_name
        runner_path.write_bytes(b"cached runner binary")
        sidecar_path = service_dir / (runner_name + ".sha256")
        sidecar_path.write_text(
            json.dumps(
                {
                    "release": "v0.40.7",
                    "sha256": AgentAssetManager.get_local_file_sha256(runner_path),
                }
            ),
            encoding="utf-8",
        )

        response = MagicMock()
        response.status_code = 403
        mock_update.side_effect = requests.HTTPError(
            "403 rate limited", response=response
        )

        assert AgentAssetManager.get_agent_runner_path(service_dir) == str(runner_path)

    @patch.object(AgentAssetManager, "update_agent_release_asset")
    def test_runner_fallback_no_cache_preserves_403(
        self, mock_update: MagicMock, tmp_path: Path
    ) -> None:
        """Without a cached binary the original HTTPError (and its 403) propagates."""
        service_dir = self._setup_service_dir(tmp_path)

        response = MagicMock()
        response.status_code = 403
        mock_update.side_effect = requests.HTTPError(
            "403 rate limited", response=response
        )

        with pytest.raises(requests.HTTPError) as exc_info:
            AgentAssetManager.get_agent_runner_path(service_dir)

        assert exc_info.value.response.status_code == 403


class TestReleaseMetadataCacheInvalidation:
    """Tests for TTL expiry and explicit invalidation of cached release metadata."""

    def _make_release(self) -> AgentRelease:
        return AgentRelease(
            owner="valory-xyz", repo="trader", release="v0.40.7", is_aea=True
        )

    def _mock_response(self) -> MagicMock:
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = VALID_RELEASE_DATA
        response.raise_for_status.return_value = None
        response.text = json.dumps(VALID_RELEASE_DATA)
        return response

    @patch("operate.services.agent_assets.requests.get")
    def test_cache_expires_after_ttl(self, mock_get: MagicMock) -> None:
        """A lookup past the TTL refetches instead of serving stale metadata."""
        mock_get.return_value = self._mock_response()
        release = self._make_release()

        with patch("operate.services.agent_assets.time.monotonic", return_value=0.0):
            release.get_url_and_hash("agent.zip")
        with patch(
            "operate.services.agent_assets.time.monotonic",
            return_value=1e9,
        ):
            release.get_url_and_hash("agent.zip")

        assert mock_get.call_count == 2

    @patch("operate.services.agent_assets.requests.get")
    def test_invalidate_cache_forces_refetch(self, mock_get: MagicMock) -> None:
        """Invalidating an entry refetches even inside the TTL window."""
        mock_get.return_value = self._mock_response()
        release = self._make_release()

        release.get_url_and_hash("agent.zip")
        release.invalidate_cache()
        release.get_url_and_hash("agent.zip")

        assert mock_get.call_count == 2

    @patch("operate.services.agent_assets.requests.get")
    def test_clear_cache_forces_refetch(self, mock_get: MagicMock) -> None:
        """The public clear helper drops entries for every release."""
        mock_get.return_value = self._mock_response()
        release = self._make_release()

        release.get_url_and_hash("agent.zip")
        clear_release_metadata_cache()
        release.get_url_and_hash("agent.zip")

        assert mock_get.call_count == 2

    @patch.object(AgentAssetManager, "download_file")
    @patch.object(AgentAssetManager, "get_local_file_sha256")
    def test_hash_mismatch_invalidates_cache(
        self, mock_sha256: MagicMock, mock_download: MagicMock, tmp_path: Path
    ) -> None:
        """A failed hash check drops the cached digest so a retry can refetch."""
        release = self._make_release()
        mock_sha256.return_value = "sha256:something-else"
        mock_download.side_effect = lambda url, save_path: save_path.write_bytes(b"x")

        with patch(
            "operate.services.agent_assets.requests.get",
            return_value=self._mock_response(),
        ) as mock_get:
            release.get_url_and_hash("agent.zip")
            with pytest.raises(ValueError, match="Hash verification failed"):
                AgentAssetManager.update_agent_release_asset(
                    target_path=tmp_path / "agent.zip",
                    agent_release_asset_name="agent.zip",
                    target_filename="agent.zip",
                    agent_release=release,
                )
            release.get_url_and_hash("agent.zip")

        assert mock_get.call_count == 2


class TestOfflineFallbackSidecarRead:
    """Tests for sidecar read failures inside the offline fallback."""

    def test_unreadable_sidecar_reraises_original_error(self, tmp_path: Path) -> None:
        """An unreadable sidecar must still surface the original request error."""
        asset_path = tmp_path / "agent.zip"
        asset_path.write_bytes(b"cached zip")
        sidecar_path = tmp_path / "agent.zip.sha256"
        sidecar_path.write_text(
            json.dumps({"release": "v0.40.7", "sha256": "sha256:abc123"}),
            encoding="utf-8",
        )

        response = MagicMock()
        response.status_code = 403
        original = requests.HTTPError("403 rate limited", response=response)

        with patch.object(Path, "read_text", side_effect=OSError("input/output error")):
            with pytest.raises(requests.HTTPError) as exc_info:
                AgentAssetManager._asset_offline_fallback(
                    asset_path, original, "v0.40.7"
                )

        assert exc_info.value is original
        assert exc_info.value.response.status_code == 403


class TestStaleSidecarRemoval:
    """Tests that a failed sidecar write does not leave a stale hash behind."""

    def test_failed_write_removes_stale_sidecar(self, tmp_path: Path) -> None:
        """A stale sidecar is removed so the fallback reports a missing one."""
        sidecar_path = tmp_path / "agent.zip.sha256"
        sidecar_path.write_text(
            json.dumps({"release": "v0.40.6", "sha256": "sha256:previous"}),
            encoding="utf-8",
        )

        with patch.object(Path, "write_text", side_effect=OSError("disk full")):
            AgentAssetManager._write_sidecar(
                sidecar_path, "v0.40.7", "sha256:new-version"
            )

        assert not sidecar_path.exists()

    def test_unlink_failure_is_tolerated(self, tmp_path: Path) -> None:
        """A read-only filesystem blocks the cleanup without raising."""
        sidecar_path = tmp_path / "agent.zip.sha256"
        sidecar_path.write_text(
            json.dumps({"release": "v0.40.6", "sha256": "sha256:previous"}),
            encoding="utf-8",
        )

        with (
            patch.object(Path, "write_text", side_effect=OSError("read-only")),
            patch.object(Path, "unlink", side_effect=OSError("read-only")),
        ):
            AgentAssetManager._write_sidecar(
                sidecar_path, "v0.40.7", "sha256:new-version"
            )

        assert sidecar_path.exists()


class TestFallbackRejectsWrongRelease:
    """Tests that the offline fallback refuses an asset from another release."""

    def _make_asset(self, tmp_path: Path, sidecar: object) -> Path:
        asset_path = tmp_path / "agent.zip"
        asset_path.write_bytes(b"cached zip")
        sidecar_path = tmp_path / "agent.zip.sha256"
        if isinstance(sidecar, str):
            sidecar_path.write_text(sidecar, encoding="utf-8")
        else:
            sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
        return asset_path

    def _error(self) -> requests.HTTPError:
        response = MagicMock()
        response.status_code = 403
        return requests.HTTPError("403 rate limited", response=response)

    def test_stale_release_is_refused(self, tmp_path: Path) -> None:
        """A cached asset from the previous release must not be deployed."""
        asset_path = self._make_asset(
            tmp_path, {"release": "v0.40.7", "sha256": "ignored"}
        )
        original = self._error()

        with pytest.raises(requests.HTTPError) as exc_info:
            AgentAssetManager._asset_offline_fallback(asset_path, original, "v0.41.0")

        assert exc_info.value is original

    def test_matching_release_is_accepted(self, tmp_path: Path) -> None:
        """A cached asset for the configured release still serves the fallback."""
        asset_path = tmp_path / "agent.zip"
        asset_path.write_bytes(b"cached zip")
        real_hash = AgentAssetManager.get_local_file_sha256(asset_path)
        (tmp_path / "agent.zip.sha256").write_text(
            json.dumps({"release": "v0.41.0", "sha256": real_hash}), encoding="utf-8"
        )

        result = AgentAssetManager._asset_offline_fallback(
            asset_path, self._error(), "v0.41.0"
        )

        assert result == str(asset_path)

    def test_legacy_untagged_sidecar_is_refused(self, tmp_path: Path) -> None:
        """A pre-tag sidecar cannot prove the release, so it is not trusted."""
        asset_path = self._make_asset(tmp_path, "sha256:abc123")
        original = self._error()

        with pytest.raises(requests.HTTPError) as exc_info:
            AgentAssetManager._asset_offline_fallback(asset_path, original, "v0.40.7")

        assert exc_info.value is original

    def test_sidecar_missing_release_key_is_refused(self, tmp_path: Path) -> None:
        """Valid JSON without a release tag is treated the same as a legacy file."""
        asset_path = self._make_asset(tmp_path, {"sha256": "sha256:abc123"})
        original = self._error()

        with pytest.raises(requests.HTTPError) as exc_info:
            AgentAssetManager._asset_offline_fallback(asset_path, original, "v0.40.7")

        assert exc_info.value is original


class TestCacheEviction:
    """Tests that expired cache entries are dropped rather than left behind."""

    @patch("operate.services.agent_assets.requests.get")
    def test_expired_entry_is_evicted_on_refetch(self, mock_get: MagicMock) -> None:
        """An expired entry is removed before the refetch replaces it."""
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = VALID_RELEASE_DATA
        response.raise_for_status.return_value = None
        response.text = json.dumps(VALID_RELEASE_DATA)
        mock_get.return_value = response

        release = AgentRelease(
            owner="valory-xyz", repo="trader", release="v0.40.7", is_aea=True
        )
        with patch("operate.services.agent_assets.time.monotonic", return_value=0.0):
            release.get_url_and_hash("agent.zip")
        with patch("operate.services.agent_assets.time.monotonic", return_value=1e9):
            release.get_url_and_hash("agent.zip")

        assert mock_get.call_count == 2


class TestGetAssetSha256:
    """Tests for AgentAssetManager.get_asset_sha256."""

    def test_uses_the_sidecar_hash(self, tmp_path: Path) -> None:
        """The sidecar's recorded hash is returned without reading the asset."""
        asset = tmp_path / "agent_runner"
        asset.write_bytes(b"binary")
        (tmp_path / "agent_runner.sha256").write_text(
            json.dumps({"release": "v1", "sha256": "sha256:recorded"})
        )
        assert AgentAssetManager.get_asset_sha256(asset) == "sha256:recorded"

    @pytest.mark.parametrize("sidecar", [None, "not json", '["sha256"]', "{}"])
    def test_falls_back_to_the_file_hash(self, tmp_path: Path, sidecar: Any) -> None:
        """Without a usable sidecar the asset itself is hashed."""
        asset = tmp_path / "agent_runner"
        asset.write_bytes(b"binary")
        if sidecar is not None:
            (tmp_path / "agent_runner.sha256").write_text(sidecar)
        expected = "sha256:" + hashlib.sha256(b"binary").hexdigest()
        assert AgentAssetManager.get_asset_sha256(asset) == expected


TRADER_HASH = "bafybeitraderhashaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
POLYSTRAT_HASH = "bafybeipolystrathashaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
THIRD_PARTY_HASH = "bafybeithirdpartyaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
AGENT_HASH = "bafybeiagenthashaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

TRADER = AgentRelease(owner="valory-xyz", repo="trader", release="v0.44.0", is_aea=True)
RELEASE_URL = "https://api.github.com/repos/valory-xyz/trader/releases/tags/v0.44.0"
PACKAGES_URL = "https://raw.githubusercontent.com/valory-xyz/trader/refs/tags/v0.44.0/packages/packages.json"

# Shapes taken from GitHub's release API and trader v0.44.0's packages/packages.json.
FULL_RELEASE: t.Dict[str, t.Any] = {
    "tag_name": "v0.44.0",
    "draft": False,
    "prerelease": False,
    "assets": [
        {
            "name": "agent_runner_linux_x64",
            "digest": "sha256:abc",
            "browser_download_url": "https://github.com/valory-xyz/trader/releases/download/v0.44.0/agent_runner_linux_x64",
        }
    ],
}
PACKAGES_JSON: t.Dict[str, t.Any] = {
    "dev": {
        "agent/valory/trader/0.1.0": AGENT_HASH,
        "service/valory/trader_pearl/0.1.0": TRADER_HASH,
        "service/valory/polymarket_trader/0.1.0": POLYSTRAT_HASH,
    },
    "third_party": {"protocol/valory/abci/0.1.0": THIRD_PARTY_HASH},
}


def _response(status: int, body: t.Any = None, *, json_error: bool = False) -> t.Any:
    """A requests response with `status` and a JSON `body`."""
    response = MagicMock(status_code=status)
    if json_error:
        response.json.side_effect = requests.exceptions.JSONDecodeError("x", "", 0)
    else:
        response.json.return_value = body
    return response


def _github(
    release: t.Any = None,
    packages: t.Any = None,
    release_status: int = 200,
    packages_status: int = 200,
) -> t.Callable[..., t.Any]:
    """Stand in for `requests.get`, answering the release and packages.json URLs."""
    answers = {
        RELEASE_URL: _response(
            release_status, FULL_RELEASE if release is None else release
        ),
        PACKAGES_URL: _response(
            packages_status, PACKAGES_JSON if packages is None else packages
        ),
    }

    def get(url: str, timeout: t.Any = None) -> t.Any:
        assert timeout is not None
        return answers[url]

    return get


@pytest.fixture(name="bundle")
def fixture_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run as a PyInstaller bundle rooted at a temp dir, without the RC marker."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    return tmp_path


class TestCheckAgentRelease:
    """check_agent_release, accepts_prereleases and AgentRelease.from_json."""

    def test_create_accepts_hash_from_trusted_release(self) -> None:
        """A service hash in the dev section of a trusted, full release is accepted, with unauthenticated requests."""
        with patch("operate.services.agent_assets.requests.get") as get:
            get.side_effect = _github()
            check_agent_release(TRADER_HASH, TRADER)
            check_agent_release(POLYSTRAT_HASH, TRADER)

        for call in get.call_args_list:
            assert set(call.kwargs) == {"timeout"}

    @pytest.mark.parametrize(
        "release",
        [
            pytest.param(
                AgentRelease("valory-xyz", "meme-ooorr", "v2.7.0", True), id="retired"
            ),
            pytest.param(
                AgentRelease("someone", "trader", "v0.44.0", True), id="owner"
            ),
            pytest.param(
                AgentRelease("valory-xyz", "trader-fork", "v0.44.0", True), id="repo"
            ),
            pytest.param(
                AgentRelease("valory-xyz", "trader", "../../x/releases/tags/v1", True),
                id="tag-path",
            ),
            pytest.param(
                AgentRelease("valory-xyz", "trader", "v0.44.0/../../../x", True),
                id="tag-valid-prefix-then-path",
            ),
            pytest.param(
                AgentRelease("valory-xyz", "trader", "v0.44.0/", True),
                id="tag-trailing-slash",
            ),
        ],
    )
    def test_create_refuses_untrusted_repo(self, release: AgentRelease) -> None:
        """A release outside the trusted repos, or with an unusable tag, is refused before any request."""
        with patch("operate.services.agent_assets.requests.get") as get:
            with pytest.raises(ServicePackageNotAllowedError, match="trusted"):
                check_agent_release(TRADER_HASH, release)

        get.assert_not_called()

    @pytest.mark.parametrize("repo", ["trader", "optimus", "connect"])
    def test_trusted_repo_case_insensitive(self, repo: str) -> None:
        """Every trusted repo is accepted whatever the case of its owner and name."""
        release = AgentRelease("Valory-XYZ", repo.upper(), "v0.44.0", True)
        response = _response(200, FULL_RELEASE)
        packages = _response(
            200, {"dev": {f"service/valory/{repo}/0.1.0": TRADER_HASH}}
        )
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=[response, packages],
        ):
            check_agent_release(TRADER_HASH, release)

    def test_create_refuses_missing_release(self) -> None:
        """A release GitHub does not show (missing, deleted or draft) is refused."""
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_github(release_status=404),
        ):
            with pytest.raises(ServicePackageNotAllowedError, match="not published"):
                check_agent_release(TRADER_HASH, TRADER)

    @pytest.mark.parametrize("draft", [True, None])
    def test_create_refuses_draft_release(self, draft: t.Any) -> None:
        """A release marked draft, or not marked either way, is refused."""
        release = {**FULL_RELEASE, "draft": draft}
        if draft is None:
            del release["draft"]
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_github(release=release),
        ):
            with pytest.raises(ServicePackageNotAllowedError, match="not published"):
                check_agent_release(TRADER_HASH, TRADER)

    @pytest.mark.parametrize("prerelease", [True, None, "absent"])
    def test_prerelease_refused_without_marker(
        self, bundle: Path, prerelease: t.Any
    ) -> None:
        """A bundle without the RC marker refuses a prerelease, or a release not marked either way."""
        release = {**FULL_RELEASE, "prerelease": prerelease}
        if prerelease == "absent":
            del release["prerelease"]
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_github(release=release),
        ):
            with pytest.raises(ServicePackageNotAllowedError, match="prerelease"):
                check_agent_release(TRADER_HASH, TRADER)

    def test_prerelease_accepted_with_marker(self, bundle: Path) -> None:
        """A bundle carrying the RC marker accepts a published prerelease."""
        (bundle / RC_BUILD_MARKER).write_text("", encoding="utf-8")
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_github(release={**FULL_RELEASE, "prerelease": True}),
        ):
            check_agent_release(TRADER_HASH, TRADER)

    def test_marker_only_read_from_bundle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The marker counts only inside a PyInstaller bundle's root."""
        (tmp_path / RC_BUILD_MARKER).write_text("", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        assert not accepts_prereleases()

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        assert not accepts_prereleases()

        bundle_root = tmp_path / "bundle"
        bundle_root.mkdir()
        (bundle_root / "sub").mkdir()
        (bundle_root / "sub" / RC_BUILD_MARKER).write_text("", encoding="utf-8")
        (bundle_root / RC_BUILD_MARKER).mkdir()
        monkeypatch.setattr(sys, "_MEIPASS", str(bundle_root), raising=False)
        assert not accepts_prereleases()

    @pytest.mark.parametrize(
        "service_hash",
        [
            pytest.param(THIRD_PARTY_HASH, id="third-party"),
            pytest.param(AGENT_HASH, id="agent"),
            pytest.param(
                "bafybeiothertagserviceaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                id="other-tag",
            ),
            pytest.param(None, id="no-hash"),
        ],
    )
    def test_hash_must_be_dev_service_of_tag(self, service_hash: t.Any) -> None:
        """Only a service entry in the tag's dev section is accepted."""
        with patch(
            "operate.services.agent_assets.requests.get", side_effect=_github()
        ) as get:
            with pytest.raises(ServicePackageNotAllowedError, match="not a service"):
                check_agent_release(service_hash, TRADER)

        assert [call.args[0] for call in get.call_args_list] == [
            RELEASE_URL,
            PACKAGES_URL,
        ]

    @pytest.mark.parametrize(
        "github",
        [
            pytest.param(dict(release_status=500), id="release-5xx"),
            pytest.param(dict(release_status=403), id="release-rate-limited-403"),
            pytest.param(dict(release_status=429), id="release-rate-limited-429"),
            pytest.param(dict(packages_status=502), id="packages-5xx"),
            pytest.param(dict(packages_status=429), id="packages-rate-limited"),
            pytest.param(
                dict(release=["not", "a", "release"]), id="release-not-object"
            ),
        ],
    )
    def test_lookup_failure_returns_download_failed(
        self, github: t.Dict[str, t.Any]
    ) -> None:
        """A lookup GitHub does not answer usefully is a lookup failure, not a refusal."""
        with patch(
            "operate.services.agent_assets.requests.get", side_effect=_github(**github)
        ):
            with pytest.raises(AgentReleaseLookupError, match="lookup failed"):
                check_agent_release(TRADER_HASH, TRADER)

        assert isinstance(AgentReleaseLookupError("x"), ServicePackageDownloadError)

    @pytest.mark.parametrize(
        "failure", [requests.ConnectionError("down"), requests.Timeout("slow")]
    )
    @pytest.mark.parametrize("failing_call", [1, 2])
    def test_lookup_network_failure_is_lookup_error(
        self, failure: Exception, failing_call: int
    ) -> None:
        """A network error or timeout on either request is a lookup failure."""
        answers: t.List[t.Any] = [
            _response(200, FULL_RELEASE),
            _response(200, PACKAGES_JSON),
        ]
        answers[failing_call - 1] = failure
        with patch("operate.services.agent_assets.requests.get", side_effect=answers):
            with pytest.raises(AgentReleaseLookupError, match="lookup failed"):
                check_agent_release(TRADER_HASH, TRADER)

    def test_packages_json_missing_or_malformed(self) -> None:
        """A missing packages.json is a refusal; an unreadable one, a lookup failure."""
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_github(packages_status=404),
        ):
            with pytest.raises(ServicePackageNotAllowedError, match="no packages"):
                check_agent_release(TRADER_HASH, TRADER)

        malformed: t.List[t.Any] = [[], {"third_party": {}}, {"dev": ["service/x"]}]
        for packages in malformed:
            with patch(
                "operate.services.agent_assets.requests.get",
                side_effect=_github(packages=packages),
            ):
                with pytest.raises(AgentReleaseLookupError, match="'dev'"):
                    check_agent_release(TRADER_HASH, TRADER)

        not_json = [_response(200, FULL_RELEASE), _response(200, json_error=True)]
        with patch("operate.services.agent_assets.requests.get", side_effect=not_json):
            with pytest.raises(AgentReleaseLookupError, match="not JSON"):
                check_agent_release(TRADER_HASH, TRADER)

    def test_lookup_ignores_cache(self, bundle: Path) -> None:
        """A release cached as full but since marked prerelease is refused at once, and the cache is refreshed."""
        with patch("operate.services.agent_assets.requests.get", side_effect=_github()):
            TRADER.get_url_and_hash("agent_runner_linux_x64")

        prerelease = {**FULL_RELEASE, "prerelease": True, "assets": []}
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_github(release=prerelease),
        ):
            with pytest.raises(ServicePackageNotAllowedError, match="prerelease"):
                check_agent_release(TRADER_HASH, TRADER)

        with patch("operate.services.agent_assets.requests.get") as get:
            with pytest.raises(ValueError, match="not found"):
                TRADER.get_url_and_hash("agent_runner_linux_x64")
        get.assert_not_called()

    def test_lookup_refreshes_runner_cache(self) -> None:
        """An accepted release's metadata serves the runner download that follows."""
        with patch("operate.services.agent_assets.requests.get", side_effect=_github()):
            check_agent_release(TRADER_HASH, TRADER)

        with patch("operate.services.agent_assets.requests.get") as get:
            url, digest = TRADER.get_url_and_hash("agent_runner_linux_x64")

        get.assert_not_called()
        assert (url, digest) == (
            FULL_RELEASE["assets"][0]["browser_download_url"],
            "sha256:abc",
        )

    def test_release_without_assets_is_not_cached(self) -> None:
        """Release metadata without `assets` is checked but never served to the runner download."""
        no_assets = {k: v for k, v in FULL_RELEASE.items() if k != "assets"}
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_github(release=no_assets),
        ):
            check_agent_release(TRADER_HASH, TRADER)

        with patch(
            "operate.services.agent_assets.requests.get",
            return_value=_response(200, FULL_RELEASE),
        ) as get:
            TRADER.get_url_and_hash("agent_runner_linux_x64")
        get.assert_called_once()

    def test_deleted_release_drops_runner_cache(self) -> None:
        """A release GitHub no longer shows is not served from the cache afterwards."""
        with patch("operate.services.agent_assets.requests.get", side_effect=_github()):
            check_agent_release(TRADER_HASH, TRADER)
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_github(release_status=404),
        ):
            with pytest.raises(ServicePackageNotAllowedError):
                check_agent_release(TRADER_HASH, TRADER)

        missing = MagicMock(status_code=404)
        missing.raise_for_status.side_effect = requests.HTTPError("404")
        with patch("operate.services.agent_assets.requests.get", return_value=missing):
            with pytest.raises(requests.HTTPError):
                TRADER.get_url_and_hash("agent_runner_linux_x64")

    @pytest.mark.parametrize(
        "agent_release",
        [
            pytest.param(None, id="null"),
            pytest.param({"repository": "trader"}, id="repository-not-object"),
            pytest.param(
                {
                    "repository": {
                        "owner": "valory-xyz",
                        "name": "trader",
                        "version": "v1",
                    }
                },
                id="no-is-aea",
            ),
            pytest.param(
                {
                    "is_aea": "true",
                    "repository": {
                        "owner": "valory-xyz",
                        "name": "trader",
                        "version": "v1",
                    },
                },
                id="is-aea-not-bool",
            ),
            pytest.param(
                {
                    "is_aea": True,
                    "repository": {"owner": "valory-xyz", "name": "trader"},
                },
                id="no-version",
            ),
            pytest.param(
                {
                    "is_aea": True,
                    "repository": {
                        "owner": "valory-xyz",
                        "name": ["trader"],
                        "version": "v1",
                    },
                },
                id="name-not-string",
            ),
            pytest.param(
                {
                    "is_aea": True,
                    "repository": {
                        "owner": ["valory-xyz"],
                        "name": "trader",
                        "version": "v1",
                    },
                },
                id="owner-not-string",
            ),
        ],
    )
    def test_agent_release_from_json_refuses_malformed(
        self, agent_release: t.Any
    ) -> None:
        """A malformed agent_release raises ValueError, not KeyError or AttributeError."""
        with pytest.raises(ValueError, match="Not an agent release"):
            AgentRelease.from_json(agent_release)

    @pytest.mark.parametrize("password_stdin", ["true", 1, None])
    def test_from_template_refuses_a_non_boolean_password_stdin(
        self, password_stdin: t.Any
    ) -> None:
        """A create or update must send `password_stdin` as a boolean; a stored one is read as is."""
        release = {
            "is_aea": False,
            "repository": {"owner": "valory-xyz", "name": "connect", "version": "v1"},
            "password_stdin": password_stdin,
        }
        with pytest.raises(ValueError, match="password_stdin"):
            AgentRelease.from_template(release)
        assert AgentRelease.from_json(release).repo == "connect"

    @pytest.mark.parametrize(
        "extra", [{}, {"password_stdin": True}, {"password_stdin": False}]  # nosec B105
    )
    def test_from_template_accepts_a_boolean_or_missing_password_stdin(
        self, extra: t.Dict[str, t.Any]
    ) -> None:
        """A boolean or absent `password_stdin` passes."""
        release = {
            "is_aea": False,
            "repository": {"owner": "valory-xyz", "name": "connect", "version": "v1"},
            **extra,
        }
        assert AgentRelease.from_template(release) == AgentRelease(
            "valory-xyz", "connect", "v1", False
        )

    def test_agent_release_from_json(self) -> None:
        """A template's agent_release reads into an AgentRelease."""
        assert AgentRelease.from_json(
            {
                "is_aea": False,
                "repository": {
                    "owner": "valory-xyz",
                    "name": "connect",
                    "version": "v0.1.27",
                },
            }
        ) == AgentRelease("valory-xyz", "connect", "v0.1.27", False)
