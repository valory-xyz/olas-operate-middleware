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
"""Tests for the agent release check in operate/services/agent_assets.py."""

import sys
import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from operate.constants import RC_BUILD_MARKER
from operate.exceptions import (
    AgentReleaseLookupError,
    EnvVariableNotAllowedError,
    ServicePackageDownloadError,
    ServicePackageNotAllowedError,
)
from operate.services.agent_assets import (
    AgentRelease,
    accepts_prereleases,
    check_agent_release,
    clear_release_metadata_cache,
)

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


@pytest.fixture(autouse=True)
def _clean_cache() -> t.Iterator[None]:
    """Each test starts and ends with an empty release cache."""
    clear_release_metadata_cache()
    yield
    clear_release_metadata_cache()


@pytest.fixture(name="bundle")
def fixture_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run as a PyInstaller bundle rooted at a temp dir, without the RC marker."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    return tmp_path


def test_create_accepts_hash_from_trusted_release() -> None:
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
        pytest.param(AgentRelease("someone", "trader", "v0.44.0", True), id="owner"),
        pytest.param(
            AgentRelease("valory-xyz", "trader-fork", "v0.44.0", True), id="repo"
        ),
        pytest.param(
            AgentRelease("valory-xyz", "trader", "../../x/releases/tags/v1", True),
            id="tag-path",
        ),
    ],
)
def test_create_refuses_untrusted_repo(release: AgentRelease) -> None:
    """A release outside the trusted repos, or with an unusable tag, is refused before any request."""
    with patch("operate.services.agent_assets.requests.get") as get:
        with pytest.raises(ServicePackageNotAllowedError, match="trusted"):
            check_agent_release(TRADER_HASH, release)

    get.assert_not_called()


@pytest.mark.parametrize("repo", ["trader", "optimus", "connect"])
def test_trusted_repo_case_insensitive(repo: str) -> None:
    """Every trusted repo is accepted whatever the case of its owner and name."""
    release = AgentRelease("Valory-XYZ", repo.upper(), "v0.44.0", True)
    response = _response(200, FULL_RELEASE)
    packages = _response(200, {"dev": {f"service/valory/{repo}/0.1.0": TRADER_HASH}})
    with patch(
        "operate.services.agent_assets.requests.get",
        side_effect=[response, packages],
    ):
        check_agent_release(TRADER_HASH, release)


def test_create_refuses_missing_release() -> None:
    """A release GitHub does not show (missing, deleted or draft) is refused."""
    with patch(
        "operate.services.agent_assets.requests.get",
        side_effect=_github(release_status=404),
    ):
        with pytest.raises(ServicePackageNotAllowedError, match="not published"):
            check_agent_release(TRADER_HASH, TRADER)


@pytest.mark.parametrize("draft", [True, None])
def test_create_refuses_draft_release(draft: t.Any) -> None:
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
def test_prerelease_refused_without_marker(bundle: Path, prerelease: t.Any) -> None:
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


def test_prerelease_accepted_with_marker(bundle: Path) -> None:
    """A bundle carrying the RC marker accepts a published prerelease."""
    (bundle / RC_BUILD_MARKER).write_text("", encoding="utf-8")
    with patch(
        "operate.services.agent_assets.requests.get",
        side_effect=_github(release={**FULL_RELEASE, "prerelease": True}),
    ):
        check_agent_release(TRADER_HASH, TRADER)


def test_marker_only_read_from_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
def test_hash_must_be_dev_service_of_tag(service_hash: t.Any) -> None:
    """Only a service entry in the tag's dev section is accepted."""
    with patch(
        "operate.services.agent_assets.requests.get", side_effect=_github()
    ) as get:
        with pytest.raises(ServicePackageNotAllowedError, match="not a service"):
            check_agent_release(service_hash, TRADER)

    assert [call.args[0] for call in get.call_args_list] == [RELEASE_URL, PACKAGES_URL]


@pytest.mark.parametrize(
    "github",
    [
        pytest.param(dict(release_status=500), id="release-5xx"),
        pytest.param(dict(release_status=403), id="release-rate-limited-403"),
        pytest.param(dict(release_status=429), id="release-rate-limited-429"),
        pytest.param(dict(packages_status=502), id="packages-5xx"),
        pytest.param(dict(packages_status=429), id="packages-rate-limited"),
        pytest.param(dict(release=["not", "a", "release"]), id="release-not-object"),
    ],
)
def test_lookup_failure_returns_download_failed(github: t.Dict[str, t.Any]) -> None:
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
    failure: Exception, failing_call: int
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


def test_packages_json_missing_or_malformed() -> None:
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


def test_lookup_ignores_cache(bundle: Path) -> None:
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


def test_lookup_refreshes_runner_cache() -> None:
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


def test_deleted_release_drops_runner_cache() -> None:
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


def test_agent_release_from_json() -> None:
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


STORED_RELEASE: t.Dict[str, t.Any] = {
    "is_aea": True,
    "repository": {"owner": "valory-xyz", "name": "trader", "version": "v0.44.0"},
}
NEXT_RELEASE: t.Dict[str, t.Any] = {
    "is_aea": True,
    "repository": {"owner": "valory-xyz", "name": "trader", "version": "v0.45.0"},
}
NEXT_RELEASE_URL = (
    "https://api.github.com/repos/valory-xyz/trader/releases/tags/v0.45.0"
)
NEXT_PACKAGES_URL = "https://raw.githubusercontent.com/valory-xyz/trader/refs/tags/v0.45.0/packages/packages.json"


def _var(value: str) -> t.Dict[str, t.Any]:
    return {"name": "V", "description": "", "provision_type": "user", "value": value}


def _create(**overrides: t.Any) -> t.Dict[str, t.Any]:
    template = {
        "name": "Trader",
        "hash": TRADER_HASH,
        "home_chain": "gnosis",
        "agent_release": STORED_RELEASE,
        "env_variables": {"GENAI_API_KEY": _var("key")},
    }
    template.update(overrides)
    return template


def _unreachable(url: str, timeout: t.Any = None) -> t.Any:
    raise requests.ConnectionError(f"{url} unreachable")


class TestApi:
    """The create and update handlers run the release check, then the env rule."""

    @pytest.fixture(name="client")
    def fixture_client(self) -> t.Iterator[t.Any]:
        """A client whose service manager holds one trader service on TRADER_HASH."""
        # pylint: disable=import-outside-toplevel
        from tests.constants import launch_client
        from tests.test_cli_unit import _make_mock_operate, _open_app

        # pylint: enable=import-outside-toplevel

        operate = _make_mock_operate()
        operate.password = "password"  # nosec
        manager = operate.service_manager.return_value
        manager.exists.return_value = True
        manager.load.return_value = MagicMock(
            hash=TRADER_HASH, agent_release=STORED_RELEASE
        )
        manager.create.return_value.json = {}
        manager.update.return_value.json = {}
        stack, app, _, _ = _open_app(operate, check_releases=True)
        with stack, launch_client(app) as client:
            client.manager = manager
            yield client

    def test_create_accepted_checks_env(self, client: t.Any) -> None:
        """A create of a trusted release's service reaches the manager, which applies the env rule."""
        with patch("operate.services.agent_assets.requests.get", side_effect=_github()):
            response = client.post("/api/v2/service", json=_create())

        assert response.status_code == 200
        assert client.manager.create.call_args.kwargs["check_env"] is True

    def test_create_refusal_is_400(self, client: t.Any) -> None:
        """A create of a hash the release does not list is a 400 and creates nothing."""
        with patch("operate.services.agent_assets.requests.get", side_effect=_github()):
            response = client.post("/api/v2/service", json=_create(hash=AGENT_HASH))

        assert response.status_code == 400
        assert response.json()["error_code"] == "SERVICE_PACKAGE_NOT_ALLOWED"
        client.manager.create.assert_not_called()

    def test_create_refuses_release_without_is_aea(self, client: t.Any) -> None:
        """An agent_release without is_aea is refused before any lookup."""
        release = {"repository": STORED_RELEASE["repository"]}
        with patch("operate.services.agent_assets.requests.get") as get:
            response = client.post(
                "/api/v2/service", json=_create(agent_release=release)
            )

        assert response.status_code == 400
        assert response.json()["error_code"] == "SERVICE_PACKAGE_NOT_ALLOWED"
        get.assert_not_called()

    @pytest.mark.parametrize("method", ["post", "put", "patch"])
    def test_lookup_failure_is_502(self, client: t.Any, method: str) -> None:
        """A failed lookup answers the download-failure 502 Pearl shows its download toast for."""
        body = _create() if method == "post" else {"hash": POLYSTRAT_HASH}
        url = "/api/v2/service" if method == "post" else "/api/v2/service/sc-1"
        with patch(
            "operate.services.agent_assets.requests.get", side_effect=_unreachable
        ):
            response = getattr(client, method)(url, json=body)

        assert response.status_code == 502
        assert response.json() == {
            "error": "Failed to download the service package. Please check the logs.",
            "error_code": "SERVICE_PACKAGE_DOWNLOAD_FAILED",
        }
        client.manager.create.assert_not_called()
        client.manager.update.assert_not_called()

    @pytest.mark.parametrize("method", ["post", "put", "patch"])
    def test_env_refusal_is_400(self, client: t.Any, method: str) -> None:
        """An env refusal from the service layer is a 400 naming the variable."""
        refusal = EnvVariableNotAllowedError("UNDECLARED", "is not declared")
        client.manager.create.side_effect = refusal
        client.manager.update.side_effect = refusal
        body = _create() if method == "post" else {"env_variables": {}}
        url = "/api/v2/service" if method == "post" else "/api/v2/service/sc-1"
        with patch("operate.services.agent_assets.requests.get", side_effect=_github()):
            response = getattr(client, method)(url, json=body)

        assert response.status_code == 400
        assert response.json() == {
            "error": "Environment variable 'UNDECLARED' is not declared.",
            "error_code": "ENV_VARIABLE_NOT_ALLOWED",
            "variable": "UNDECLARED",
        }

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({}, id="absent"),
            pytest.param({"hash": TRADER_HASH}, id="same-hash"),
            pytest.param(
                {"hash": TRADER_HASH, "agent_release": STORED_RELEASE},
                id="same-hash-and-release",
            ),
            pytest.param(
                {"agent_release": {**STORED_RELEASE, "is_aea": False}},
                id="is-aea-only",
            ),
        ],
    )
    def test_unchanged_hash_update_makes_no_lookup(
        self, client: t.Any, method: str, body: t.Dict[str, t.Any]
    ) -> None:
        """An update keeping the hash and the release needs no GitHub, so it works while GitHub is unreachable."""
        body = {**body, "env_variables": {"GENAI_API_KEY": _var("new")}}
        with patch(
            "operate.services.agent_assets.requests.get", side_effect=_unreachable
        ) as get:
            response = getattr(client, method)("/api/v2/service/sc-1", json=body)

        assert response.status_code == 200
        get.assert_not_called()
        assert client.manager.update.call_args.kwargs["check_env"] is True

    def test_unchanged_agent_release_makes_no_lookup(self, client: t.Any) -> None:
        """Sending the stored agent_release with the stored hash asks GitHub nothing."""
        with patch("operate.services.agent_assets.requests.get") as get:
            response = client.patch(
                "/api/v2/service/sc-1",
                json={"hash": TRADER_HASH, "agent_release": STORED_RELEASE},
            )

        assert response.status_code == 200
        get.assert_not_called()

    def test_hash_change_runs_release_check(self, client: t.Any) -> None:
        """A hash change is checked against the stored release, then reaches the manager."""
        with patch(
            "operate.services.agent_assets.requests.get", side_effect=_github()
        ) as get:
            accepted = client.patch(
                "/api/v2/service/sc-1", json={"hash": POLYSTRAT_HASH}
            )
            refused = client.patch("/api/v2/service/sc-1", json={"hash": AGENT_HASH})

        assert accepted.status_code == 200
        assert refused.status_code == 400
        assert refused.json()["error_code"] == "SERVICE_PACKAGE_NOT_ALLOWED"
        assert get.call_count == 4
        client.manager.update.assert_called_once()

    @pytest.mark.parametrize(
        ("release", "status"),
        [
            pytest.param(NEXT_RELEASE, 400, id="hash-not-in-new-release"),
            pytest.param(
                {
                    "is_aea": True,
                    "repository": {
                        "owner": "valory-xyz",
                        "name": "meme-ooorr",
                        "version": "v0.44.0",
                    },
                },
                400,
                id="untrusted-repo",
            ),
        ],
    )
    def test_agent_release_change_runs_release_check(
        self, client: t.Any, release: t.Dict[str, t.Any], status: int
    ) -> None:
        """Changing agent_release with the hash kept checks the stored hash against the new release."""
        packages = _response(
            200, {"dev": {"service/valory/trader_pearl/0.1.0": AGENT_HASH}}
        )
        answers = {
            NEXT_RELEASE_URL: _response(200, FULL_RELEASE),
            NEXT_PACKAGES_URL: packages,
        }
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=lambda url, timeout: answers[url],
        ):
            response = client.patch(
                "/api/v2/service/sc-1", json={"agent_release": release}
            )

        assert response.status_code == status
        assert response.json()["error_code"] == "SERVICE_PACKAGE_NOT_ALLOWED"
        client.manager.update.assert_not_called()

    def test_agent_release_change_accepted(self, client: t.Any) -> None:
        """Moving to a release that lists the stored hash is accepted."""
        packages = _response(
            200, {"dev": {"service/valory/trader_pearl/0.1.0": TRADER_HASH}}
        )
        answers = {
            NEXT_RELEASE_URL: _response(200, FULL_RELEASE),
            NEXT_PACKAGES_URL: packages,
        }
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=lambda url, timeout: answers[url],
        ):
            response = client.put(
                "/api/v2/service/sc-1",
                json={"agent_release": NEXT_RELEASE, "env_variables": {}},
            )

        assert response.status_code == 200

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_package_download_failure_is_502(
        self, client: t.Any, method: str
    ) -> None:
        """A package that fails to download on update answers the download-failure 502."""
        client.manager.update.side_effect = ServicePackageDownloadError("ipfs down")
        response = getattr(client, method)("/api/v2/service/sc-1", json={})

        assert response.status_code == 502
        assert response.json()["error_code"] == "SERVICE_PACKAGE_DOWNLOAD_FAILED"

    def test_hash_change_refuses_malformed_stored_release(self, client: t.Any) -> None:
        """A hash change on a service whose stored agent_release is malformed is refused before any lookup."""
        client.manager.load.return_value.agent_release = {"repository": "trader"}
        with patch("operate.services.agent_assets.requests.get") as get:
            response = client.patch(
                "/api/v2/service/sc-1", json={"hash": POLYSTRAT_HASH}
            )

        assert response.status_code == 400
        assert response.json() == {
            "error": "'agent_release' must name a supported agent release."
        }
        get.assert_not_called()
        client.manager.update.assert_not_called()

    def test_revoked_release_existing_service_keeps_working(
        self, client: t.Any
    ) -> None:
        """A service whose release GitHub no longer shows still accepts unchanged-hash updates, starts and stops."""
        with (
            patch(
                "operate.services.agent_assets.requests.get",
                side_effect=_github(release_status=404, packages_status=404),
            ) as get,
            patch("operate.cli.validated_safe_id", side_effect=lambda x: x),
        ):
            update = client.patch(
                "/api/v2/service/sc-1",
                json={"env_variables": {"GENAI_API_KEY": _var("new")}},
            )
            client.manager.load.return_value.json = {}
            client.manager.load.return_value.deployment.json = {}
            start = client.post("/api/v2/service/sc-1")
            stop = client.post("/api/v2/service/sc-1/deployment/stop")

        assert (update.status_code, start.status_code, stop.status_code) == (
            200,
            200,
            200,
        )
        get.assert_not_called()


def test_starts_without_service_list() -> None:
    """The middleware ships no service list and its app starts without one."""
    # pylint: disable=import-outside-toplevel
    from operate.data import DATA_DIR

    from tests.test_cli_unit import _make_mock_operate, _open_app

    # pylint: enable=import-outside-toplevel

    assert not (DATA_DIR / "service_allowlist.json").exists()
    stack, app, _, _ = _open_app(_make_mock_operate(), check_releases=True)
    with stack:
        assert app is not None
