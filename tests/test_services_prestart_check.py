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

"""Tests for operate/services/prestart_check.py."""

import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional
from unittest.mock import MagicMock, patch

import pytest
import requests

from operate.constants import AGENT_RELEASE_ENV_VAR
from operate.operate_types import PrestartCheckStatus
from operate.services.prestart_check import (
    DATA_API_BASE_URL,
    DEFAULT_CLOB_HOST,
    GAMMA_API_BASE_URL,
    POLYMARKET_PROBE_RETRIES,
    POLYMARKET_PROBE_TIMEOUT,
    POLYMARKET_UNREACHABLE,
    _is_reachable,
    polymarket_hosts,
    run_prestart_check,
)
from operate.services.service import Service

MODULE = "operate.services.prestart_check"
SERVICE_HEADER = "name: trader\nauthor: valory\nversion: 0.1.0\n"
LEDGER_OVERRIDE = """public_id: valory/ledger:0.19.0
type: connection
config:
  ledger_apis:
    polygon:
      address: ${POLYGON_LEDGER_RPC:str:http://localhost:8545}
"""
# Trimmed from trader's packages/valory/services/polymarket_trader/service.yaml.
POLYMARKET_OVERRIDE = """public_id: valory/polymarket_client:0.1.0:bafybeicblltx7ha3ulthg7bzfccuqqyjmihhrvfeztlgrlcoxhr7kf6nbq
type: connection
config:
  host: ${POLYMARKET_CLOB_HOST:str:https://clob.polymarket.com}
  chain_id: ${POLYMARKET_CHAIN_ID:int:137}
  safe_contract_addresses: ${SAFE_CONTRACT_ADDRESSES:dict:{"polygon":"0x0000000000000000000000000000000000000000"}}
  polygon_ledger_rpc: ${POLYGON_LEDGER_RPC:str:https://polygon-rpc.com}
  is_running_on_polymarket: ${IS_RUNNING_ON_POLYMARKET:bool:true}
"""
POLYMARKET_HOSTS = [DEFAULT_CLOB_HOST, DATA_API_BASE_URL, GAMMA_API_BASE_URL]
PASSED = {"status": PrestartCheckStatus.PASSED, "issues": []}
FAILED = {"status": PrestartCheckStatus.FAILED, "issues": [POLYMARKET_UNREACHABLE]}
NOT_SUPPORTED = {"status": PrestartCheckStatus.NOT_SUPPORTED, "issues": []}
ERROR = {"status": PrestartCheckStatus.ERROR, "issues": []}


def _service(
    tmp_path: Path,
    overrides: Optional[List[str]] = None,
    env: Optional[Dict[str, str]] = None,
) -> MagicMock:
    package = tmp_path / "trader"
    package.mkdir(parents=True, exist_ok=True)
    pages = [SERVICE_HEADER, *(overrides or [])]
    (package / "service.yaml").write_text("---\n".join(pages), encoding="utf-8")
    service = MagicMock()
    service.service_config_id = "sc-1"
    service.path = tmp_path
    service.package_absolute_path = package
    service.agent_release = {"is_aea": True}
    service.env_variables = {
        name: {"value": value} for name, value in (env or {}).items()
    }
    service.env_variables_as_environment = lambda: Service.env_variables_as_environment(
        service
    )
    return service


def _polystrat(tmp_path: Path, env: Optional[Dict[str, str]] = None) -> MagicMock:
    return _service(tmp_path, [LEDGER_OVERRIDE, POLYMARKET_OVERRIDE], env)


@pytest.fixture(name="head")
def fixture_head() -> Iterator[MagicMock]:
    """Patch the HEAD probe; every host answers unless a test says otherwise."""
    with patch(f"{MODULE}.requests.head", return_value=MagicMock()) as head:
        yield head


def _probed(head: MagicMock) -> List[str]:
    return sorted(call.args[0] for call in head.call_args_list)


def _host_raises(down: str, error: Exception) -> Callable[..., MagicMock]:
    """A HEAD stub where `down` raises `error` and every other host answers."""

    def _head(url: str, **_: Any) -> MagicMock:
        if url == down:
            raise error
        return MagicMock(status_code=200)

    return _head


class TestPolymarketHosts:
    """Tests for polymarket_hosts."""

    def test_polymarket_service_hosts(self, tmp_path: Path) -> None:
        """A Polymarket service calls the CLOB, data and gamma hosts."""
        assert polymarket_hosts(_polystrat(tmp_path)) == POLYMARKET_HOSTS

    def test_similarly_named_connection_is_not_polymarket(self, tmp_path: Path) -> None:
        """Only the polymarket_client connection itself counts, not a name that starts like it."""
        override = POLYMARKET_OVERRIDE.replace(
            "valory/polymarket_client:", "valory/polymarket_client_v2:"
        )
        assert polymarket_hosts(_service(tmp_path, [override])) == []

    def test_service_without_override_has_none(self, tmp_path: Path) -> None:
        """A service with no Polymarket connection override calls no Polymarket host."""
        assert polymarket_hosts(_service(tmp_path, [LEDGER_OVERRIDE])) == []

    def test_release_tag_reaches_the_env(self, tmp_path: Path) -> None:
        """The env the hosts are read with is the agent's, release tag included."""
        override = POLYMARKET_OVERRIDE.replace(
            "${POLYMARKET_CLOB_HOST:str:https://clob.polymarket.com}",
            "${AGENT_RELEASE_VERSION:str:none}",
        )
        service = _service(tmp_path, [override])
        service.agent_release = {"is_aea": True, "repository": {"version": "v0.44.0"}}
        with patch.dict("os.environ", {AGENT_RELEASE_ENV_VAR: "inherited"}):
            assert polymarket_hosts(service)[0] == "v0.44.0"


class TestRunPrestartCheck:
    """Tests for run_prestart_check."""

    def test_prestart_check_non_polymarket_not_supported_without_runner(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """Omenstrat has no Polymarket override: not_supported, nothing probed."""
        result = run_prestart_check(_service(tmp_path, [LEDGER_OVERRIDE]))
        assert result == NOT_SUPPORTED
        head.assert_not_called()

    def test_prestart_check_polymarket_flag_false(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A Polymarket override turned off by the service env is not_supported."""
        service = _polystrat(tmp_path, {"IS_RUNNING_ON_POLYMARKET": "false"})
        assert run_prestart_check(service) == NOT_SUPPORTED
        head.assert_not_called()

    @pytest.mark.parametrize("status_code", [200, 301, 403, 404, 500])
    def test_prestart_check_all_hosts_answer_passes(
        self, tmp_path: Path, head: MagicMock, status_code: int
    ) -> None:
        """Any HTTP answer from every host passes, redirects not followed."""
        head.return_value = MagicMock(status_code=status_code)
        assert run_prestart_check(_polystrat(tmp_path)) == PASSED
        assert _probed(head) == sorted(POLYMARKET_HOSTS)
        for call in head.call_args_list:
            assert 0 < call.kwargs["timeout"] <= POLYMARKET_PROBE_TIMEOUT == 10
            assert call.kwargs["allow_redirects"] is False

    @pytest.mark.parametrize(
        "error",
        [
            requests.Timeout("timed out"),
            requests.ConnectionError("connection refused"),
            requests.exceptions.SSLError("bad certificate"),
        ],
    )
    @pytest.mark.parametrize("down", POLYMARKET_HOSTS)
    def test_prestart_check_one_host_unreachable_fails(
        self, tmp_path: Path, head: MagicMock, down: str, error: Exception
    ) -> None:
        """One host that does not answer fails the check with exactly POLYMARKET_UNREACHABLE."""
        head.side_effect = _host_raises(down, error)
        assert run_prestart_check(_polystrat(tmp_path)) == FAILED

    def test_a_dropped_connection_is_retried(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A host that resets the connection once and then answers passes."""
        attempts: List[str] = []
        # Real reset shape minus urllib3's ProtocolError layer; only the outer type matters.
        reset = requests.ConnectionError(
            ConnectionResetError(54, "Connection reset by peer")
        )

        def _head(url: str, **_: Any) -> MagicMock:
            attempts.append(url)
            if url == GAMMA_API_BASE_URL and attempts.count(url) == 1:
                raise reset
            return MagicMock(status_code=200)

        head.side_effect = _head
        assert run_prestart_check(_polystrat(tmp_path)) == PASSED
        assert attempts.count(GAMMA_API_BASE_URL) == 2

    def test_a_host_that_keeps_dropping_fails_after_the_retries(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A host that resets every attempt is unreachable after 1 + the retries."""
        head.side_effect = _host_raises(
            GAMMA_API_BASE_URL, requests.ConnectionError("Connection reset by peer")
        )
        assert run_prestart_check(_polystrat(tmp_path)) == FAILED
        gamma = [c for c in head.call_args_list if c.args[0] == GAMMA_API_BASE_URL]
        assert len(gamma) == 1 + POLYMARKET_PROBE_RETRIES == 3

    @pytest.mark.parametrize(
        "error",
        [
            requests.exceptions.ReadTimeout("read timed out"),
            requests.exceptions.ConnectTimeout("connect timed out"),
            requests.exceptions.SSLError("bad cert"),
        ],
        ids=["read-timeout", "connect-timeout", "tls"],
    )
    def test_only_a_dropped_connection_is_retried(
        self, tmp_path: Path, head: MagicMock, error: Exception
    ) -> None:
        """A timeout or TLS error counts the host unreachable at once."""
        head.side_effect = _host_raises(GAMMA_API_BASE_URL, error)
        assert run_prestart_check(_polystrat(tmp_path)) == FAILED
        assert _probed(head).count(GAMMA_API_BASE_URL) == 1

    @pytest.mark.parametrize(
        "error",
        [
            requests.exceptions.MissingSchema("No scheme supplied"),
            requests.exceptions.InvalidSchema("No connection adapters"),
            requests.exceptions.InvalidURL("Invalid URL"),
        ],
        ids=["missing-schema", "invalid-schema", "invalid-url"],
    )
    def test_a_malformed_host_is_an_error_not_unreachable(
        self, tmp_path: Path, head: MagicMock, error: Exception
    ) -> None:
        """A bad configured host is a config fault, not the network, so it's error."""
        head.side_effect = _host_raises(DEFAULT_CLOB_HOST, error)
        assert run_prestart_check(_polystrat(tmp_path)) == ERROR
        assert _probed(head).count(DEFAULT_CLOB_HOST) == 1

    @pytest.mark.parametrize("clob_host", ["clob.polymarket.com", "ftp://clob.x"])
    def test_a_configured_host_requests_rejects_is_an_error(
        self, tmp_path: Path, head: MagicMock, clob_host: str
    ) -> None:
        """The URL errors requests itself raises for a bad configured host give error."""

        def _head(url: str, **_: Any) -> MagicMock:
            # Where requests rejects a URL, before any network I/O.
            prepared = requests.Request("HEAD", url).prepare()
            requests.Session().get_adapter(str(prepared.url))
            return MagicMock(status_code=200)

        head.side_effect = _head
        service = _polystrat(tmp_path, {"POLYMARKET_CLOB_HOST": clob_host})
        assert run_prestart_check(service) == ERROR

    def test_retries_stop_at_the_deadline(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """No retry starts once the check's deadline has passed."""
        dropped = threading.Event()

        def _head(url: str, **_: Any) -> MagicMock:
            if url == GAMMA_API_BASE_URL:
                dropped.set()
                raise requests.ConnectionError("Connection reset by peer")
            return MagicMock(status_code=200)

        head.side_effect = _head
        # The clock reads past the deadline once gamma has dropped its first attempt.
        with patch(
            f"{MODULE}.time.monotonic",
            side_effect=lambda: (
                POLYMARKET_PROBE_TIMEOUT + 1.0 if dropped.is_set() else 0.0
            ),
        ):
            assert run_prestart_check(_polystrat(tmp_path)) == FAILED
        assert _probed(head).count(GAMMA_API_BASE_URL) == 1

    def test_each_attempt_gets_only_the_time_left(self, head: MagicMock) -> None:
        """A retry's request timeout is what remains of the deadline, not a fresh 10 s."""
        head.side_effect = [requests.ConnectionError("reset"), MagicMock()]
        with patch(f"{MODULE}.time.monotonic", side_effect=[0.0, 7.5]):
            assert _is_reachable(GAMMA_API_BASE_URL, True, deadline=10.0)
        timeouts = [c.kwargs["timeout"] for c in head.call_args_list]
        assert timeouts == [POLYMARKET_PROBE_TIMEOUT, 2.5]

    def test_no_retry_starts_exactly_at_the_deadline(self, head: MagicMock) -> None:
        """With no time left, no request is sent with a zero timeout."""
        head.side_effect = requests.ConnectionError("reset")
        with patch(f"{MODULE}.time.monotonic", side_effect=[0.0, 10.0]):
            assert not _is_reachable(GAMMA_API_BASE_URL, True, deadline=10.0)
        assert head.call_count == 1

    def test_unreachable_copy_is_the_contract(self) -> None:
        """The issue text is trader's, unchanged."""
        assert POLYMARKET_UNREACHABLE == {
            "code": "polymarket_unreachable",
            "title": "Can't reach Polymarket",
            "description": (
                "Polystrat can't connect to Polymarket's trading service from this "
                "network, so it can't place bets. Start the agent again once "
                "Polymarket is reachable from this network."
            ),
        }

    def test_values_pearl_fills_at_deploy_do_not_break_the_check(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """Before deploy Pearl sends computed values as empty strings; only host and the flag are read."""
        service = _polystrat(
            tmp_path, {"SAFE_CONTRACT_ADDRESSES": "", "POLYMARKET_CHAIN_ID": ""}
        )
        assert run_prestart_check(service) == PASSED
        assert _probed(head) == sorted(POLYMARKET_HOSTS)

    def test_a_host_that_hangs_fails_within_the_deadline(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A host still pending when the deadline passes counts as unreachable."""
        release = threading.Event()
        hung_host_returned = threading.Event()

        def _head(url: str, **_: Any) -> MagicMock:
            if url == GAMMA_API_BASE_URL:
                release.wait(5)
                hung_host_returned.set()
            return MagicMock(status_code=200)

        head.side_effect = _head
        try:
            with (
                patch(f"{MODULE}.POLYMARKET_PROBE_TIMEOUT", 0.2),
                patch(f"{MODULE}.logger") as logger,
            ):
                assert run_prestart_check(_polystrat(tmp_path)) == FAILED
            assert not hung_host_returned.is_set()
            assert GAMMA_API_BASE_URL in logger.warning.call_args.args[0]
        finally:
            release.set()

    def test_prestart_check_uses_configured_clob_host(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A CLOB host set in the service env is probed instead of the default."""
        service = _polystrat(tmp_path, {"POLYMARKET_CLOB_HOST": "https://clob.example"})
        run_prestart_check(service)
        assert _probed(head) == sorted(
            ["https://clob.example", DATA_API_BASE_URL, GAMMA_API_BASE_URL]
        )

    def test_empty_clob_host_falls_back_to_default(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """An empty CLOB host, as Pearl sends before it computes one, probes the default."""
        run_prestart_check(_polystrat(tmp_path, {"POLYMARKET_CLOB_HOST": ""}))
        assert _probed(head) == sorted(POLYMARKET_HOSTS)

    def test_prestart_check_probes_in_parallel(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """All hosts are in flight at once, so the check takes one probe's time."""
        barrier = threading.Barrier(len(POLYMARKET_HOSTS), timeout=2)

        def _head(*_: Any, **__: Any) -> MagicMock:
            barrier.wait()  # breaks, erroring the check, unless every host waits together
            return MagicMock(status_code=200)

        head.side_effect = _head
        assert run_prestart_check(_polystrat(tmp_path)) == PASSED

    def test_probes_use_the_runtime_ca_bundle(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """The probes verify TLS with the CA bundle the agent gets at start."""
        with (
            patch(
                "operate.services.deployment_runner.get_runtime_ca_bundle_env",
                return_value={"REQUESTS_CA_BUNDLE": "/bundle.pem"},
            ),
            patch(
                "operate.services.deployment_runner._is_usable_ca_bundle_path",
                return_value=False,
            ),
        ):
            run_prestart_check(_polystrat(tmp_path))
        assert {call.kwargs["verify"] for call in head.call_args_list} == {
            "/bundle.pem"
        }

    def test_probes_verify_tls_without_a_runtime_ca_bundle(
        self, tmp_path: Path, head: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no CA bundle to point at, TLS is still verified with the default store."""
        monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
        with patch(
            "operate.services.deployment_runner.get_runtime_ca_bundle_env",
            return_value={},
        ):
            run_prestart_check(_polystrat(tmp_path))
        assert {call.kwargs["verify"] for call in head.call_args_list} == {True}

    def test_override_without_the_flag_is_not_supported(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A Polymarket override that never says it runs on Polymarket is not checked."""
        override = POLYMARKET_OVERRIDE.replace(
            "  is_running_on_polymarket: ${IS_RUNNING_ON_POLYMARKET:bool:true}\n", ""
        )
        assert run_prestart_check(_service(tmp_path, [override])) == NOT_SUPPORTED
        head.assert_not_called()

    @pytest.mark.parametrize(
        "content",
        [None, "name: [unclosed\n", "just a string\n---\n- not a mapping\n"],
        ids=["missing", "unparsable", "malformed-override"],
    )
    def test_prestart_check_unreadable_config_is_error(
        self, tmp_path: Path, head: MagicMock, content: Optional[str]
    ) -> None:
        """A service.yaml that is missing or can't be parsed is an error, cause logged."""
        service = _polystrat(tmp_path)
        service_yaml = service.package_absolute_path / "service.yaml"
        if content is None:
            service_yaml.unlink()
        else:
            service_yaml.write_text(content, encoding="utf-8")
        with patch(f"{MODULE}.logger") as logger:
            assert run_prestart_check(service) == ERROR
        head.assert_not_called()
        logger.exception.assert_called_once()
        assert "sc-1" in logger.exception.call_args.args[0]

    def test_prestart_check_never_raises(self, tmp_path: Path, head: MagicMock) -> None:
        """An unexpected exception is an error, never raised to the route."""
        head.side_effect = RuntimeError("boom")
        assert run_prestart_check(_polystrat(tmp_path)) == ERROR

    def test_prestart_check_launches_no_runner(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """Neither the runner download nor any subprocess is touched, whatever the service."""
        with (
            patch("operate.services.agent_assets.get_agent_runner_path") as runner_path,
            patch(f"{MODULE}.get_agent_runner_path", create=True) as imported_path,
            patch("subprocess.run") as run,
            patch("subprocess.Popen") as popen,
        ):
            run_prestart_check(_polystrat(tmp_path))
            run_prestart_check(_service(tmp_path / "omen", [LEDGER_OVERRIDE]))
        runner_path.assert_not_called()
        imported_path.assert_not_called()
        run.assert_not_called()
        popen.assert_not_called()
