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
"""Tests for the service create and update handlers' release check and env rule in operate/cli.py."""

import threading
import typing as t
from unittest.mock import MagicMock, patch

import pytest
import requests

from operate.data import DATA_DIR
from operate.exceptions import (
    EnvVariableNotAllowedError,
    PackageServiceConfigError,
    ServicePackageDownloadError,
)

from tests.constants import launch_client
from tests.test_agent_assets import (
    AGENT_HASH,
    FULL_RELEASE,
    POLYSTRAT_HASH,
    TRADER_HASH,
    _github,
    _response,
)
from tests.test_cli_unit import _make_mock_operate, _open_app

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


def _next_release_github(service_hash: str) -> t.Callable[..., t.Any]:
    """Stand in for `requests.get`: NEXT_RELEASE is a full release whose packages.json lists `service_hash`."""
    answers = {
        NEXT_RELEASE_URL: _response(200, FULL_RELEASE),
        NEXT_PACKAGES_URL: _response(
            200, {"dev": {"service/valory/trader_pearl/0.1.0": service_hash}}
        ),
    }
    return lambda url, timeout: answers[url]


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

    def test_release_check_runs_off_the_event_loop(self, client: t.Any) -> None:
        """The GitHub lookup runs on a worker thread, so a slow GitHub does not stall other requests."""
        threads: t.List[threading.Thread] = []
        with patch(
            "operate.cli.check_agent_release",
            side_effect=lambda *_: threads.append(threading.current_thread()),
        ):
            response = client.post("/api/v2/service", json=_create())

        assert response.status_code == 200
        assert len(threads) == 1
        assert threads[0] is not threading.main_thread()
        assert threads[0].name.startswith("ThreadPoolExecutor")

    def test_create_refusal_is_400(self, client: t.Any) -> None:
        """A create of a hash the release does not list is a 400 and creates nothing."""
        with (
            patch("operate.services.agent_assets.requests.get", side_effect=_github()),
            patch("operate.cli.logger") as mock_logger,
        ):
            response = client.post("/api/v2/service", json=_create(hash=AGENT_HASH))

        assert response.status_code == 400
        assert response.json() == {
            "error": "The service package is not from a trusted, accepted agent release.",
            "error_code": "SERVICE_PACKAGE_NOT_ALLOWED",
        }
        assert AGENT_HASH in mock_logger.warning.call_args.args[0]
        client.manager.create.assert_not_called()

    @pytest.mark.parametrize("method", ["post", "put", "patch"])
    @pytest.mark.parametrize(
        "is_aea", [None, "false", 1, "absent"], ids=["null", "string", "int", "absent"]
    )
    def test_release_without_boolean_is_aea_is_refused(
        self, client: t.Any, method: str, is_aea: t.Any
    ) -> None:
        """An agent_release whose is_aea is missing or not a boolean is refused before any lookup, and nothing is stored."""
        release: t.Dict[str, t.Any] = {**STORED_RELEASE, "is_aea": is_aea}
        if is_aea == "absent":
            del release["is_aea"]
        body = (
            _create(agent_release=release)
            if method == "post"
            else {"agent_release": release}
        )
        url = "/api/v2/service" if method == "post" else "/api/v2/service/sc-1"
        with patch("operate.services.agent_assets.requests.get") as get:
            response = getattr(client, method)(url, json=body)

        assert response.status_code == 400
        assert response.json() == {
            "error": "'agent_release' must name a supported agent release."
        }
        get.assert_not_called()
        client.manager.create.assert_not_called()
        client.manager.update.assert_not_called()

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
        with (
            patch("operate.services.agent_assets.requests.get", side_effect=_github()),
            patch("operate.cli.logger") as mock_logger,
        ):
            response = getattr(client, method)(url, json=body)

        assert response.status_code == 400
        assert response.json() == {
            "error": "A service environment variable is not allowed. Please check the logs.",
            "error_code": "ENV_VARIABLE_NOT_ALLOWED",
            "variable": "UNDECLARED",
        }
        assert "'UNDECLARED' is not declared" in mock_logger.warning.call_args.args[0]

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

    def test_concurrent_updates_are_checked_one_at_a_time(self, client: t.Any) -> None:
        """An update of a service waits for one in progress, so it is checked against the stored result of that one."""
        first_check_started = threading.Event()
        release_first_check = threading.Event()
        events: t.List[str] = []

        def check(service_hash: str, _release: t.Any) -> None:
            events.append(f"check {service_hash}")
            if service_hash == POLYSTRAT_HASH:
                first_check_started.set()
                assert release_first_check.wait(timeout=10)

        stored = {"hash": TRADER_HASH, "agent_release": STORED_RELEASE}

        def update(**kwargs: t.Any) -> MagicMock:
            events.append(f"update {kwargs['service_template']}")
            stored.update(kwargs["service_template"])
            return MagicMock(json={})

        client.manager.load.side_effect = lambda **_: MagicMock(**stored)
        client.manager.update.side_effect = update
        with patch("operate.cli.check_agent_release", side_effect=check):
            first = threading.Thread(
                target=client.patch,
                args=("/api/v2/service/sc-1",),
                kwargs={"json": {"hash": POLYSTRAT_HASH}},
            )
            first.start()
            assert first_check_started.wait(timeout=10)
            second = threading.Thread(
                target=client.patch,
                args=("/api/v2/service/sc-1",),
                kwargs={"json": {"agent_release": NEXT_RELEASE}},
            )
            second.start()
            second.join(timeout=0.5)
            assert second.is_alive()
            assert events == [f"check {POLYSTRAT_HASH}"]
            release_first_check.set()
            first.join(timeout=10)
            second.join(timeout=10)

        assert events == [
            f"check {POLYSTRAT_HASH}",
            f"update {{'hash': '{POLYSTRAT_HASH}'}}",
            f"check {POLYSTRAT_HASH}",
            f"update {{'agent_release': {NEXT_RELEASE}}}",
        ]

    def test_updates_of_other_services_do_not_wait(self, client: t.Any) -> None:
        """The lock is per service: an update of one service goes on while another's release check is in progress."""
        first_check_started = threading.Event()
        release_first_check = threading.Event()

        def check(_hash: str, _release: t.Any) -> None:
            first_check_started.set()
            assert release_first_check.wait(timeout=10)

        stored = {"hash": TRADER_HASH, "agent_release": STORED_RELEASE}
        client.manager.load.side_effect = lambda **_: MagicMock(**stored)
        client.manager.update.return_value = MagicMock(json={})
        with patch("operate.cli.check_agent_release", side_effect=check):
            first = threading.Thread(
                target=client.patch,
                args=("/api/v2/service/sc-1",),
                kwargs={"json": {"hash": POLYSTRAT_HASH}},
            )
            first.start()
            try:
                assert first_check_started.wait(timeout=10)
                other = client.patch("/api/v2/service/sc-2", json={"name": "other"})
                assert other.status_code == 200
                assert first.is_alive()
            finally:
                release_first_check.set()
                first.join(timeout=10)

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
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_next_release_github(AGENT_HASH),
        ):
            response = client.patch(
                "/api/v2/service/sc-1", json={"agent_release": release}
            )

        assert response.status_code == status
        assert response.json()["error_code"] == "SERVICE_PACKAGE_NOT_ALLOWED"
        client.manager.update.assert_not_called()

    def test_agent_release_change_accepted(self, client: t.Any) -> None:
        """Moving to a release that lists the stored hash is accepted."""
        with patch(
            "operate.services.agent_assets.requests.get",
            side_effect=_next_release_github(TRADER_HASH),
        ):
            response = client.put(
                "/api/v2/service/sc-1",
                json={"agent_release": NEXT_RELEASE, "env_variables": {}},
            )

        assert response.status_code == 200

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(ServicePackageDownloadError("ipfs down"), id="download"),
            pytest.param(
                PackageServiceConfigError("service.yaml is empty"), id="service-yaml"
            ),
        ],
    )
    def test_update_package_download_failure_is_502(
        self, client: t.Any, method: str, error: Exception
    ) -> None:
        """A package that fails to download, or whose service.yaml is unreadable, answers the download-failure 502."""
        client.manager.update.side_effect = error
        response = getattr(client, method)("/api/v2/service/sc-1", json={})

        assert response.status_code == 502
        assert response.json()["error_code"] == "SERVICE_PACKAGE_DOWNLOAD_FAILED"

    def test_hash_change_refuses_malformed_stored_release(self, client: t.Any) -> None:
        """A hash change on a service whose stored agent_release is malformed is refused before any lookup, naming the stored release and logging the service."""
        client.manager.load.return_value.agent_release = {"repository": "trader"}
        with (
            patch("operate.services.agent_assets.requests.get") as get,
            patch("operate.cli.logger") as logger,
        ):
            response = client.patch(
                "/api/v2/service/sc-1", json={"hash": POLYSTRAT_HASH}
            )

        assert response.status_code == 400
        assert "stored 'agent_release' is unusable" in response.json()["error"]
        assert "sc-1" in logger.warning.call_args.args[0]
        get.assert_not_called()
        client.manager.update.assert_not_called()

    def test_sent_release_recovers_a_malformed_stored_one(self, client: t.Any) -> None:
        """A hash change that also sends a well-formed agent_release is checked against the sent one, so a malformed stored release does not block it."""
        client.manager.load.return_value.agent_release = {"repository": "trader"}
        with (
            patch("operate.services.agent_assets.requests.get", side_effect=_github()),
            patch("operate.cli.logger") as logger,
        ):
            response = client.patch(
                "/api/v2/service/sc-1",
                json={"hash": POLYSTRAT_HASH, "agent_release": STORED_RELEASE},
            )

        assert response.status_code == 200
        client.manager.update.assert_called_once()
        logger.warning.assert_not_called()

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
    """`operate/data` holds no list file, and building the app does not look for one."""
    assert not (DATA_DIR / "service_allowlist.json").exists()
    stack, app, _, _ = _open_app(_make_mock_operate(), check_releases=True)
    with stack:
        assert app is not None
