#!/usr/bin/env python3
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
# -------------------------------------------------------------
"""Source code to download agent assets from GitHub releases."""

import hashlib
import json
import os
import platform
import shutil
import stat
import sys
import sysconfig
import time
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, Tuple

import requests
from aea.configurations.data_types import PackageType, PublicId
from aea.helpers.logging import setup_logger
from aea.package_manager.v1 import PackageManagerV1

from operate.constants import (
    AGENT_RELEASE_TAG,
    AGENT_RUNNER_PREFIX,
    CONFIG_JSON,
    DEFAULT_TIMEOUT,
    RC_BUILD_MARKER,
    TRUSTED_AGENT_REPOS,
)
from operate.exceptions import AgentReleaseLookupError, ServicePackageNotAllowedError
from operate.utils import pyinstaller_bundle_root

# In-process cache for release metadata keyed by (owner, repo, release).
# Each entry stores the response dict and a monotonic timestamp so the cache
# can be invalidated after ``_CACHE_TTL_SECONDS``.  Release assets *can* be
# replaced under the same tag, so a TTL prevents serving stale URLs/hashes
# indefinitely in a long-running daemon.
_CACHE_TTL_SECONDS = 300  # 5 minutes
_release_metadata_cache: Dict[Tuple[str, str, str], Tuple[dict, float]] = {}
# A release vouches only for its own packages (dev), not its dependencies (third_party).
_OWN_PACKAGES_SECTION = PackageManagerV1.LocalPackageType.DEV.value
_SERVICE_KEY_PREFIX = f"{PackageType.SERVICE.value}/"


def clear_release_metadata_cache() -> None:
    """Clear the release metadata cache, rather than reaching into the private dict."""
    _release_metadata_cache.clear()


@dataclass
class AgentRelease:
    """Agent release dataclass."""

    owner: str
    repo: str
    release: str
    is_aea: bool

    @classmethod
    def from_json(cls, agent_release: Any) -> "AgentRelease":
        """The release a service template or config names in `agent_release`; ValueError unless it has string owner, name and version and a boolean `is_aea`."""
        repository = (
            agent_release.get("repository") if isinstance(agent_release, dict) else None
        )
        if not isinstance(repository, dict):
            raise ValueError(f"Not an agent release: {agent_release!r}")
        owner, repo, release = (
            repository.get(key) for key in ("owner", "name", "version")
        )
        is_aea = agent_release.get("is_aea")
        if not (
            isinstance(is_aea, bool)
            and isinstance(owner, str)
            and isinstance(repo, str)
            and isinstance(release, str)
        ):
            raise ValueError(f"Not an agent release: {agent_release!r}")
        return cls(is_aea=is_aea, owner=owner, repo=repo, release=release)

    @classmethod
    def from_template(cls, agent_release: Any) -> "AgentRelease":
        """`from_json` for an `agent_release` a create or update sends, which must also give `password_stdin`, if at all, as a boolean.

        Stored configs are read with `from_json` alone, so a value stored before this check (quickstart, a hand edit) never blocks a start.
        """
        release = cls.from_json(agent_release)
        if not isinstance(agent_release.get("password_stdin", False), bool):
            raise ValueError(
                f"agent_release.password_stdin must be a boolean: {agent_release!r}"
            )
        return release

    @property
    def release_url(self) -> str:
        """Get release  api url."""
        return f"https://api.github.com/repos/{self.owner}/{self.repo}/releases/tags/{self.release}"

    @property
    def packages_json_url(self) -> str:
        """The URL of `packages/packages.json` at this release's tag."""
        return f"https://raw.githubusercontent.com/{self.owner}/{self.repo}/refs/tags/{self.release}/packages/packages.json"

    def invalidate_cache(self) -> None:
        """Drop this release's cached metadata so the next lookup refetches."""
        _release_metadata_cache.pop((self.owner, self.repo, self.release), None)

    def cache_release_data(self, release_data: Dict[str, Any]) -> None:
        """Keep freshly fetched release metadata for the runner download, which reads its `assets`."""
        if "assets" not in release_data:
            return
        _release_metadata_cache[(self.owner, self.repo, self.release)] = (
            release_data,
            time.monotonic(),
        )

    def get_url_and_hash(self, asset_name: str) -> tuple[str, str]:
        """Get download url and asset sha256 hash."""
        cache_key = (self.owner, self.repo, self.release)
        cached = _release_metadata_cache.get(cache_key)
        now = time.monotonic()
        if cached is not None and (now - cached[1]) < _CACHE_TTL_SECONDS:
            release_data = cached[0]
        else:
            _release_metadata_cache.pop(cache_key, None)
            response = requests.get(self.release_url, timeout=DEFAULT_TIMEOUT)
            response.raise_for_status()
            release_data = response.json()
            if "assets" not in release_data:
                body_preview = response.text[:200]
                raise ValueError(
                    f"GitHub release response for {self.release_url} "
                    f"(status {response.status_code}) missing 'assets' key. "
                    f"Body: {body_preview}"
                )
            self.cache_release_data(release_data)

        assets_filtered = [i for i in release_data["assets"] if i["name"] == asset_name]
        if not assets_filtered:
            raise ValueError(
                f"Asset {asset_name} not found in release {self.release_url}"
            )
        asset = assets_filtered[0]
        file_hash = asset["digest"]
        file_url = asset["browser_download_url"]

        return file_url, file_hash


def accepts_prereleases() -> bool:
    """Whether this build carries the RC marker."""
    bundle_root = pyinstaller_bundle_root()
    return bundle_root is not None and (bundle_root / RC_BUILD_MARKER).is_file()


def _fetch_json(url: str) -> Any:
    """GET `url` as JSON; `None` when GitHub answers 404."""
    try:
        response = requests.get(url, timeout=DEFAULT_TIMEOUT)
    except requests.RequestException as e:
        raise AgentReleaseLookupError(f"Agent release lookup failed: {e}") from e
    if response.status_code == HTTPStatus.NOT_FOUND:
        return None
    if response.status_code != HTTPStatus.OK:
        raise AgentReleaseLookupError(
            f"Agent release lookup failed: {url} answered {response.status_code}."
        )
    try:
        return response.json()
    except ValueError as e:
        raise AgentReleaseLookupError(
            f"Agent release lookup failed: {url} is not JSON."
        ) from e


def check_agent_release(service_hash: str, agent_release: AgentRelease) -> None:
    """Raise ServicePackageNotAllowedError unless the hash is a service of a trusted, accepted release of agent_release; AgentReleaseLookupError when the lookup fails."""
    name = f"{agent_release.owner}/{agent_release.repo}@{agent_release.release}"
    repo_key = (agent_release.owner.lower(), agent_release.repo.lower())
    if repo_key not in TRUSTED_AGENT_REPOS or not AGENT_RELEASE_TAG.fullmatch(
        agent_release.release
    ):
        raise ServicePackageNotAllowedError(
            f"The agent release {name} is not from a trusted agent repository."
        )

    agent_release.invalidate_cache()
    release_data = _fetch_json(agent_release.release_url)
    if release_data is None:
        raise ServicePackageNotAllowedError(
            f"The agent release {name} is not published."
        )
    if not isinstance(release_data, dict):
        raise AgentReleaseLookupError(
            f"Agent release lookup failed: {name} is not a release object."
        )
    agent_release.cache_release_data(release_data)
    if release_data.get("draft") is not False:
        raise ServicePackageNotAllowedError(
            f"The agent release {name} is not published."
        )
    if release_data.get("prerelease") is not False and not accepts_prereleases():
        raise ServicePackageNotAllowedError(
            f"The agent release {name} is a prerelease."
        )

    packages = _fetch_json(agent_release.packages_json_url)
    if packages is None:
        raise ServicePackageNotAllowedError(
            f"The agent release {name} has no packages/packages.json."
        )
    own = packages.get(_OWN_PACKAGES_SECTION) if isinstance(packages, dict) else None
    if not isinstance(own, dict):
        raise AgentReleaseLookupError(
            f"Agent release lookup failed: packages/packages.json of {name} has no '{_OWN_PACKAGES_SECTION}' object."
        )
    if not any(
        key.startswith(_SERVICE_KEY_PREFIX) and value == service_hash
        for key, value in own.items()
    ):
        raise ServicePackageNotAllowedError(
            f"The service package {service_hash} is not a service of the agent release {name}."
        )


class AgentAssetManager:
    """Agent Asset Manager."""

    logger = setup_logger(name="operate.agent_asset_manager")
    _runner_environment_logged = False

    @staticmethod
    def get_python_environment_architecture() -> str:
        """Get the Python environment architecture used for runner selection."""
        if platform.system() != "Windows":
            machine = platform.machine().lower()
            if machine in ("x86_64", "amd64"):
                return "x64"
            if machine in ("arm64", "aarch64"):
                return "arm64"
            raise ValueError(f"unsupported arch: {platform.machine()}")

        python_platform = sysconfig.get_platform().lower()
        if python_platform == "win-amd64":
            return "x64"
        if python_platform == "win-arm64":
            return "arm64"
        raise ValueError(
            f"unsupported Windows Python platform: {sysconfig.get_platform()}"
        )

    @classmethod
    def log_runner_environment_details(cls) -> None:
        """Log Python and platform details used for runner resolution."""
        if cls._runner_environment_logged:
            return

        cls.logger.info(
            "Resolving agent runner with system=%s machine=%s python_platform=%s sys_executable=%s python_version=%s",
            platform.system(),
            platform.machine(),
            sysconfig.get_platform(),
            sys.executable,
            sys.version,
        )
        cls._runner_environment_logged = True

    @staticmethod
    def get_agent_runner_executable_name() -> str:
        """Get runner executable name by platform running."""
        if platform.system() == "Darwin":
            os_name = "macos"
        elif platform.system() == "Windows":
            os_name = "windows"
        elif platform.system() == "Linux":
            os_name = "linux"
        else:
            raise ValueError("Platform not supported!")

        arch = AgentAssetManager.get_python_environment_architecture()
        if arch == "arm64" and os_name == "windows":
            raise ValueError(f"{platform.system()} arm64 is not supported!")

        exec_name = f"{AGENT_RUNNER_PREFIX}_{os_name}_{arch}"
        if platform.system() == "Windows":
            exec_name += ".exe"
        return exec_name

    @staticmethod
    def parse_agent(public_id_str: str) -> Tuple[str, str]:
        """Get authorn and name from agent public string id."""
        public_id = PublicId.from_str(public_id_string=public_id_str)
        return (public_id.author, public_id.name)

    @classmethod
    def download_file(cls, url: str, save_path: Path) -> None:
        """Download file of agent runner."""
        try:
            # Send a GET request to the URL
            response = requests.get(url, stream=True, timeout=DEFAULT_TIMEOUT)
            response.raise_for_status()  # Raise an error for bad status codes (4xx or 5xx)

            # Open the file in binary write mode and save the content
            with open(save_path, "wb") as file:
                for chunk in response.iter_content(chunk_size=8192):
                    file.write(chunk)

            cls.logger.info(f"File downloaded and saved to {save_path}")
        except requests.exceptions.RequestException as e:
            cls.logger.error(f"Error downloading file: {e}")
            raise

    @classmethod
    def get_agent_release_from_service_dir(cls, service_dir: Path) -> AgentRelease:
        """Get agent release object according to public id."""
        service_config_file = service_dir / CONFIG_JSON
        service_config = json.loads(service_config_file.read_text())
        if "agent_release" not in service_config:
            raise ValueError(f"Agent release details are not found in {service_config}")
        return AgentRelease.from_json(service_config["agent_release"])

    @staticmethod
    def get_local_file_sha256(path: Path) -> str:
        """Get local file sha256."""
        sha256_hash = hashlib.sha256()
        with open(path, "rb") as f:
            for byte_block in iter(lambda: f.read(4096), b""):
                sha256_hash.update(byte_block)
        return "sha256:" + sha256_hash.hexdigest()

    @staticmethod
    def _sidecar_path(asset_path: Path) -> Path:
        """Get the path of the .sha256 sidecar recording an asset's verified hash."""
        return asset_path.parent / (asset_path.name + ".sha256")

    @staticmethod
    def capabilities_path(asset_path: Path) -> Path:
        """Get the path of the file recording what a probe of the asset found."""
        return asset_path.parent / (asset_path.name + ".capabilities.json")

    @classmethod
    def get_asset_sha256(cls, asset_path: Path) -> str:
        """Get an asset's sha256 from its verified sidecar, else by hashing the file."""
        with suppress(OSError, ValueError, KeyError, TypeError):
            sidecar = json.loads(cls._sidecar_path(asset_path).read_text("utf-8"))
            return str(sidecar["sha256"])
        return cls.get_local_file_sha256(asset_path)

    @classmethod
    def _write_sidecar(cls, sidecar_path: Path, release: str, file_hash: str) -> None:
        """Record a verified hash; an I/O failure here must not fail the deployment.

        The release tag is stored alongside the hash: while the API is down the
        expected content hash is unknowable, but the expected tag is not, so it
        is what lets the fallback tell a current asset from a stale one.
        """
        try:
            sidecar_path.write_text(
                json.dumps({"release": release, "sha256": file_hash}),
                encoding="utf-8",
            )
        except OSError:
            cls.logger.warning(
                "Failed to write sidecar %s; offline fallback may not work",
                sidecar_path,
            )
            # A leftover sidecar would claim the previous version's hash, so the
            # fallback would report a mismatch rather than a missing sidecar.
            with suppress(OSError):
                sidecar_path.unlink(missing_ok=True)

    @classmethod
    def update_agent_release_asset(
        cls,
        target_path: Path,
        agent_release_asset_name: str,
        target_filename: str,
        agent_release: AgentRelease,
    ) -> None:
        """Download agent release asset (e.g., agent_runner or agent.zip)."""
        download_url, remote_file_hash = agent_release.get_url_and_hash(
            agent_release_asset_name
        )

        sidecar_path = cls._sidecar_path(target_path)

        if target_path.exists():
            # check sha
            current_file_hash = cls.get_local_file_sha256(target_path)
            if remote_file_hash == current_file_hash:
                cls.logger.info(
                    "local and remote files hashes are match, nothing to download"
                )
                # Write sidecar so the offline fallback can validate even
                # for zips downloaded before this feature shipped.
                cls._write_sidecar(
                    sidecar_path, agent_release.release, remote_file_hash
                )
                return
            cls.logger.info(
                "local and remote files hashes does not match, go to download"
            )
        else:
            cls.logger.info("local file not found, go to download")

        with TemporaryDirectory() as tmp_dir:
            tmp_file = Path(tmp_dir) / target_filename
            cls.download_file(download_url, tmp_file)
            # Verify hash of downloaded file
            downloaded_hash = cls.get_local_file_sha256(tmp_file)
            if downloaded_hash != remote_file_hash:
                # The cached digest may predate an asset re-upload under the
                # same tag; drop it so a retry refetches instead of failing
                # identically for the rest of the TTL window.
                agent_release.invalidate_cache()
                raise ValueError(
                    f"Hash verification failed for {target_filename}!\n"
                    f"Expected: {remote_file_hash}\n"
                    f"Got:      {downloaded_hash}\n"
                    f"Downloaded file may be corrupted or tampered."
                )
            cls.logger.info(f"Hash verification passed: {downloaded_hash}")
            # copy2 writes to target_path; clean up only if it started
            # writing (a partial copy leaves a corrupt file).  Errors
            # before this point (download, hash verify) leave target_path
            # untouched so the offline fallback can still use it.
            try:
                shutil.copy2(tmp_file, target_path)
                # Inside the guard: a chmod failure would otherwise leave a
                # correct-but-unexecutable binary that the next run's hash-match
                # fast path would accept.
                if (
                    os.name == "posix" and "agent_runner" in target_filename
                ):  # pragma: no cover
                    target_path.chmod(target_path.stat().st_mode | stat.S_IEXEC)
            except Exception:
                target_path.unlink(missing_ok=True)
                raise

        # Written outside the download block so a sidecar I/O failure does not
        # destroy the freshly verified asset.
        cls._write_sidecar(sidecar_path, agent_release.release, remote_file_hash)

    @classmethod
    def _asset_offline_fallback(
        cls, asset_path: Path, exc: requests.RequestException, expected_release: str
    ) -> str:
        """Validate a cached asset via its .sha256 sidecar when the API is down.

        Re-raises the original ``exc`` (preserving its type and ``.response``
        attribute for callers that need 403 detection) when the fallback
        cannot be used, including when the cached asset belongs to a different
        release than ``expected_release``.
        """
        sidecar_path = cls._sidecar_path(asset_path)
        if not asset_path.exists():
            cls.logger.error(
                "GitHub API unavailable (%s) and no cached %s found",
                exc,
                asset_path.name,
            )
            raise exc
        if not sidecar_path.exists():
            cls.logger.error(
                "GitHub API unavailable (%s) and no .sha256 sidecar "
                "found for cached %s — cannot verify integrity",
                exc,
                asset_path.name,
            )
            raise exc
        try:
            sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
            stored_release = sidecar["release"]
            stored_hash = sidecar["sha256"]
        except OSError as read_exc:
            cls.logger.error(
                "GitHub API unavailable (%s) and sidecar %s unreadable (%s)",
                exc,
                sidecar_path.name,
                read_exc,
            )
            raise exc from read_exc
        except (ValueError, KeyError, TypeError) as parse_exc:
            # Pre-dates the tagged sidecar, so it cannot prove which release the
            # cached asset belongs to. Refuse rather than risk a stale agent.
            cls.logger.error(
                "GitHub API unavailable (%s) and sidecar %s does not record a "
                "release tag (%s) — cannot confirm the cached %s is current",
                exc,
                sidecar_path.name,
                parse_exc,
                asset_path.name,
            )
            raise exc from parse_exc
        if stored_release != expected_release:
            cls.logger.error(
                "GitHub API unavailable (%s) and cached %s is release %s, but %s "
                "is configured — refusing to deploy a stale agent",
                exc,
                asset_path.name,
                stored_release,
                expected_release,
            )
            raise exc
        local_hash = cls.get_local_file_sha256(asset_path)
        if stored_hash != local_hash:
            cls.logger.error(
                "GitHub API unavailable (%s) and cached %s hash mismatch "
                "(expected %s, got %s)",
                exc,
                asset_path.name,
                stored_hash,
                local_hash,
            )
            raise exc
        cls.logger.warning(
            "GitHub API unavailable; using cached %s, last-known-good hash verified",
            asset_path.name,
        )
        return str(asset_path)

    @classmethod
    def get_agent_runner_path(cls, service_dir: Path) -> str:
        """Get path to the agent runner bin placed.

        Falls back to a cached binary validated via its .sha256 sidecar
        when the GitHub API is unreachable (network error, 403 rate limit, etc.).
        """
        cls.log_runner_environment_details()
        agent_runner_name = cls.get_agent_runner_executable_name()
        agent_runner_path: Path = service_dir / agent_runner_name
        agent_release = cls.get_agent_release_from_service_dir(service_dir=service_dir)

        try:
            cls.update_agent_release_asset(
                target_path=agent_runner_path,
                agent_release_asset_name=agent_runner_name,
                target_filename=agent_runner_name,
                agent_release=agent_release,
            )
        except requests.RequestException as exc:
            return cls._asset_offline_fallback(
                agent_runner_path, exc, agent_release.release
            )

        return str(agent_runner_path)

    @classmethod
    def get_agent_code_path(cls, service_dir: Path) -> str:
        """Get path to the agent code zip archive.

        Falls back to a cached agent.zip validated via its .sha256 sidecar
        when the GitHub API is unreachable (network error, 403 rate limit, etc.).
        """
        agent_cache_dir = service_dir / "agent_cache"
        agent_cache_dir.mkdir(exist_ok=True)
        agent_zip_path: Path = agent_cache_dir / "agent.zip"
        agent_release = cls.get_agent_release_from_service_dir(service_dir=service_dir)

        try:
            cls.update_agent_release_asset(
                target_path=agent_zip_path,
                agent_release_asset_name="agent.zip",
                target_filename="agent.zip",
                agent_release=agent_release,
            )
        except requests.RequestException as exc:
            return cls._asset_offline_fallback(
                agent_zip_path, exc, agent_release.release
            )

        return str(agent_zip_path)

    @staticmethod
    def extract_agent_zip(zip_path: Path, extract_dir: Path) -> None:
        """Extract agent zip archive to directory.

        Assumes the zip contains a root folder 'agent/' and extracts its contents
        directly into extract_dir (skipping the 'agent' folder level).
        """
        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zip_ref:
            for member in zip_ref.namelist():
                # Skip directories
                if member.endswith("/"):
                    continue
                # Expect all files to be under 'agent/' folder
                if not member.startswith("agent/"):
                    raise ValueError(
                        f"Unexpected file in agent.zip: {member}. "
                        "Expected all files to be under 'agent/' folder."
                    )
                # Remove 'agent/' prefix from path
                target_path = extract_dir / member[6:]  # len('agent/') = 6
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with zip_ref.open(member) as source, open(target_path, "wb") as target:
                    shutil.copyfileobj(source, target)
        AgentAssetManager.logger.info(f"Extracted {zip_path} to {extract_dir}")


def get_agent_runner_path(service_dir: Path) -> str:
    """Get path to the agent runner bin placed."""
    return AgentAssetManager.get_agent_runner_path(
        service_dir=service_dir,
    )


def get_agent_code_path(service_dir: Path) -> str:
    """Get path to the agent code zip archive."""
    return AgentAssetManager.get_agent_code_path(
        service_dir=service_dir,
    )
