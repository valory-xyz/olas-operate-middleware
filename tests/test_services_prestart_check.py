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
    HOST_PROBE_RETRIES,
    HOST_PROBE_TIMEOUT,
    PrestartCheckError,
    _is_reachable,
    declared_prestart_check,
    run_prestart_check,
)
from operate.services.service import Service

MODULE = "operate.services.prestart_check"
CLOB_HOST = "https://clob.polymarket.com"
DATA_API_HOST = "https://data-api.polymarket.com"
GAMMA_API_HOST = "https://gamma-api.polymarket.com"
DECLARED_HOSTS = [CLOB_HOST, DATA_API_HOST, GAMMA_API_HOST]
ISSUE = {
    "code": "polymarket_unreachable",
    "title": "Can't reach Polymarket",
    "description": "Polystrat can't connect to Polymarket's trading service.",
}
SERVICE_DOCUMENT = """name: polymarket_trader
author: valory
version: 0.1.0
agent: valory/trader:0.1.0:bafybeiexkuo2sifj4k67ij7nkwxj6wvk2kjgi3mxn6xstwtrk64txr55dm
number_of_agents: 1
deployment:
  agent:
    ports:
      0:
        8716: 8716
"""
PRESTART_CHECK_BLOCK = """  prestart_check:
    hosts:
      - ${POLYMARKET_CLOB_HOST:str:https://clob.polymarket.com}
      - https://data-api.polymarket.com
      - https://gamma-api.polymarket.com
    issue:
      code: polymarket_unreachable
      title: Can't reach Polymarket
      description: Polystrat can't connect to Polymarket's trading service.
"""
LEDGER_OVERRIDE = """public_id: valory/ledger:0.19.0
type: connection
config:
  ledger_apis:
    polygon:
      address: ${POLYGON_LEDGER_RPC:str:http://localhost:8545}
"""
PASSED = {"status": PrestartCheckStatus.PASSED, "issues": []}
FAILED = {"status": PrestartCheckStatus.FAILED, "issues": [ISSUE]}
NOT_SUPPORTED = {"status": PrestartCheckStatus.NOT_SUPPORTED, "issues": []}
ERROR = {"status": PrestartCheckStatus.ERROR, "issues": []}


def _service(
    tmp_path: Path,
    prestart_check: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> MagicMock:
    package = tmp_path / "trader"
    package.mkdir(parents=True, exist_ok=True)
    pages = [SERVICE_DOCUMENT + (prestart_check or ""), LEDGER_OVERRIDE]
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
    return _service(tmp_path, PRESTART_CHECK_BLOCK, env)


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


class TestDeclaredPrestartCheck:
    """Tests for declared_prestart_check."""

    def test_reads_the_declared_hosts_and_issue(self, tmp_path: Path) -> None:
        """The block under `deployment` gives the hosts, env applied, and the issue."""
        assert declared_prestart_check(_polystrat(tmp_path)) == {
            "hosts": DECLARED_HOSTS,
            "issue": ISSUE,
        }

    def test_a_package_that_declares_nothing_has_no_check(self, tmp_path: Path) -> None:
        """No `prestart_check` under `deployment` (Omenstrat) means no check."""
        assert declared_prestart_check(_service(tmp_path)) is None

    def test_a_service_document_without_deployment_has_no_check(
        self, tmp_path: Path
    ) -> None:
        """A service document with no `deployment` at all has no check either."""
        service = _service(tmp_path)
        service_yaml = service.package_absolute_path / "service.yaml"
        service_yaml.write_text("name: x\nauthor: valory\n", encoding="utf-8")
        assert declared_prestart_check(service) is None

    def test_the_service_env_reaches_the_hosts(self, tmp_path: Path) -> None:
        """A host set in the service env replaces the declared default."""
        service = _polystrat(tmp_path, {"POLYMARKET_CLOB_HOST": "https://clob.x"})
        declared = declared_prestart_check(service)
        assert declared is not None
        assert declared["hosts"][0] == "https://clob.x"

    def test_an_empty_env_value_keeps_the_declared_default(
        self, tmp_path: Path
    ) -> None:
        """Pearl sends values it computes at deploy as empty strings; the default applies."""
        service = _polystrat(tmp_path, {"POLYMARKET_CLOB_HOST": ""})
        declared = declared_prestart_check(service)
        assert declared is not None
        assert declared["hosts"] == DECLARED_HOSTS

    def test_release_tag_reaches_the_env(self, tmp_path: Path) -> None:
        """The env the hosts are read with is the agent's, release tag included."""
        block = PRESTART_CHECK_BLOCK.replace(
            "${POLYMARKET_CLOB_HOST:str:https://clob.polymarket.com}",
            "${AGENT_RELEASE_VERSION:str:none}",
        )
        service = _service(tmp_path, block)
        service.agent_release = {"is_aea": True, "repository": {"version": "v0.44.0"}}
        with patch.dict("os.environ", {AGENT_RELEASE_ENV_VAR: "inherited"}):
            declared = declared_prestart_check(service)
        assert declared is not None
        assert declared["hosts"][0] == "v0.44.0"

    @pytest.mark.parametrize(
        "block",
        [
            "  prestart_check: just a string\n",
            "  prestart_check:\n    issue: {code: c, title: t, description: d}\n",
            "  prestart_check:\n    hosts: []\n    issue: {code: c, title: t, description: d}\n",
            "  prestart_check:\n    hosts: https://a\n    issue: {code: c, title: t, description: d}\n",
            "  prestart_check:\n    hosts: ['']\n    issue: {code: c, title: t, description: d}\n",
            "  prestart_check:\n    hosts: [https://a]\n",
            "  prestart_check:\n    hosts: [https://a]\n    issue: {title: t, description: d}\n",
            "  prestart_check:\n    hosts: [https://a]\n    issue: {code: c, description: d}\n",
            "  prestart_check:\n    hosts: [https://a]\n    issue: {code: c, title: t}\n",
            "  prestart_check:\n    hosts: [https://a]\n    issue: {code: 1, title: t, description: d}\n",
            "  prestart_check:\n    hosts: [https://a]\n    issue: {code: c, title: '', description: d}\n",
            "  prestart_check:\n    hosts: [https://a]\n    issue: {code: c, title: t, description: 1}\n",
            "  prestart_check:\n    hosts: ['${NO_DEFAULT_HOST:str}']\n    issue: {code: c, title: t, description: d}\n",
        ],
        ids=[
            "not-a-mapping",
            "no-hosts",
            "empty-hosts",
            "hosts-not-a-list",
            "empty-host",
            "no-issue",
            "issue-missing-code",
            "issue-missing-title",
            "issue-missing-description",
            "issue-code-not-text",
            "issue-title-empty",
            "issue-description-not-text",
            "unresolvable-host",
        ],
    )
    def test_a_malformed_block_is_an_error(self, tmp_path: Path, block: str) -> None:
        """A declared block that isn't the contract's raises, so the check reports error."""
        with pytest.raises(PrestartCheckError):
            declared_prestart_check(_service(tmp_path, block))


class TestRunPrestartCheck:
    """Tests for run_prestart_check."""

    def test_prestart_check_non_polymarket_not_supported_without_runner(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """Omenstrat's package declares no prestart check: not_supported, nothing probed, outcome logged."""
        service = _service(tmp_path)
        with patch("operate.services.prestart_check.logger") as logger:
            result = run_prestart_check(service)
        assert result == NOT_SUPPORTED
        head.assert_not_called()
        logger.info.assert_called_once()
        message = logger.info.call_args.args[0]
        assert service.service_config_id in message
        assert "not_supported" in message

    @pytest.mark.parametrize("status_code", [200, 301, 403, 404, 500])
    def test_prestart_check_all_hosts_answer_passes(
        self, tmp_path: Path, head: MagicMock, status_code: int
    ) -> None:
        """Any HTTP answer from every host passes, redirects not followed."""
        head.return_value = MagicMock(status_code=status_code)
        assert run_prestart_check(_polystrat(tmp_path)) == PASSED
        assert _probed(head) == sorted(DECLARED_HOSTS)
        for call in head.call_args_list:
            assert 0 < call.kwargs["timeout"] <= HOST_PROBE_TIMEOUT == 10
            assert call.kwargs["allow_redirects"] is False

    @pytest.mark.parametrize(
        "error",
        [
            requests.Timeout("timed out"),
            requests.ConnectionError("connection refused"),
            requests.exceptions.SSLError("bad certificate"),
        ],
    )
    @pytest.mark.parametrize("down", DECLARED_HOSTS)
    def test_prestart_check_one_host_unreachable_fails(
        self, tmp_path: Path, head: MagicMock, down: str, error: Exception
    ) -> None:
        """One host that does not answer fails the check with exactly the declared issue."""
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
            if url == GAMMA_API_HOST and attempts.count(url) == 1:
                raise reset
            return MagicMock(status_code=200)

        head.side_effect = _head
        assert run_prestart_check(_polystrat(tmp_path)) == PASSED
        assert attempts.count(GAMMA_API_HOST) == 2

    def test_a_host_that_keeps_dropping_fails_after_the_retries(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A host that resets every attempt is unreachable after 1 + the retries."""
        head.side_effect = _host_raises(
            GAMMA_API_HOST, requests.ConnectionError("Connection reset by peer")
        )
        assert run_prestart_check(_polystrat(tmp_path)) == FAILED
        gamma = [c for c in head.call_args_list if c.args[0] == GAMMA_API_HOST]
        assert len(gamma) == 1 + HOST_PROBE_RETRIES == 3

    @pytest.mark.parametrize(
        "error",
        [
            requests.exceptions.ReadTimeout("read timed out"),
            requests.exceptions.ConnectTimeout("connect timed out"),
            requests.exceptions.SSLError("bad cert"),
            requests.exceptions.TooManyRedirects("redirect loop"),
        ],
        ids=["read-timeout", "connect-timeout", "tls", "other-request-error"],
    )
    def test_only_a_dropped_connection_is_retried(
        self, tmp_path: Path, head: MagicMock, error: Exception
    ) -> None:
        """A timeout, TLS or other request error counts the host unreachable at once."""
        head.side_effect = _host_raises(GAMMA_API_HOST, error)
        assert run_prestart_check(_polystrat(tmp_path)) == FAILED
        assert _probed(head).count(GAMMA_API_HOST) == 1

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
        head.side_effect = _host_raises(CLOB_HOST, error)
        assert run_prestart_check(_polystrat(tmp_path)) == ERROR
        assert _probed(head).count(CLOB_HOST) == 1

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
            if url == GAMMA_API_HOST:
                dropped.set()
                raise requests.ConnectionError("Connection reset by peer")
            return MagicMock(status_code=200)

        head.side_effect = _head
        # The clock reads past the deadline once gamma has dropped its first attempt.
        with patch(
            f"{MODULE}.time.monotonic",
            side_effect=lambda: (HOST_PROBE_TIMEOUT + 1.0 if dropped.is_set() else 0.0),
        ):
            assert run_prestart_check(_polystrat(tmp_path)) == FAILED
        assert _probed(head).count(GAMMA_API_HOST) == 1

    def test_each_attempt_gets_only_the_time_left(self, head: MagicMock) -> None:
        """A retry's request timeout is what remains of the deadline, not a fresh 10 s."""
        head.side_effect = [requests.ConnectionError("reset"), MagicMock()]
        with patch(f"{MODULE}.time.monotonic", side_effect=[0.0, 7.5]):
            assert _is_reachable(GAMMA_API_HOST, True, deadline=10.0)
        timeouts = [c.kwargs["timeout"] for c in head.call_args_list]
        assert timeouts == [HOST_PROBE_TIMEOUT, 2.5]

    def test_no_retry_starts_exactly_at_the_deadline(self, head: MagicMock) -> None:
        """With no time left, no request is sent with a zero timeout."""
        head.side_effect = requests.ConnectionError("reset")
        with patch(f"{MODULE}.time.monotonic", side_effect=[0.0, 10.0]):
            assert not _is_reachable(GAMMA_API_HOST, True, deadline=10.0)
        assert head.call_count == 1

    def test_a_host_that_hangs_fails_within_the_deadline(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A host still pending when the deadline passes counts as unreachable."""
        release = threading.Event()
        hung_host_returned = threading.Event()

        def _head(url: str, **_: Any) -> MagicMock:
            if url == GAMMA_API_HOST:
                release.wait(5)
                hung_host_returned.set()
            return MagicMock(status_code=200)

        head.side_effect = _head
        try:
            with (
                patch(f"{MODULE}.HOST_PROBE_TIMEOUT", 0.2),
                patch(f"{MODULE}.logger") as logger,
            ):
                assert run_prestart_check(_polystrat(tmp_path)) == FAILED
            assert not hung_host_returned.is_set()
            assert GAMMA_API_HOST in logger.warning.call_args.args[0]
        finally:
            release.set()

    def test_prestart_check_uses_configured_clob_host(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """A CLOB host set in the service env is probed instead of the default."""
        service = _polystrat(tmp_path, {"POLYMARKET_CLOB_HOST": "https://clob.example"})
        run_prestart_check(service)
        assert _probed(head) == sorted(
            ["https://clob.example", DATA_API_HOST, GAMMA_API_HOST]
        )

    def test_empty_clob_host_falls_back_to_default(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """An empty CLOB host, as Pearl sends before it computes one, probes the default."""
        run_prestart_check(_polystrat(tmp_path, {"POLYMARKET_CLOB_HOST": ""}))
        assert _probed(head) == sorted(DECLARED_HOSTS)

    def test_prestart_check_probes_in_parallel(
        self, tmp_path: Path, head: MagicMock
    ) -> None:
        """All hosts are in flight at once, so the check takes one probe's time."""
        barrier = threading.Barrier(len(DECLARED_HOSTS), timeout=2)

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
            run_prestart_check(_service(tmp_path / "omen"))
        runner_path.assert_not_called()
        imported_path.assert_not_called()
        run.assert_not_called()
        popen.assert_not_called()
