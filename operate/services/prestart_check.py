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
"""Check, before a start, that the hosts a service's package declares answer."""

import os
import time
import typing as t
from concurrent.futures import ThreadPoolExecutor, wait

import requests
from aea.helpers.env_vars import apply_env_variables
from aea.helpers.logging import setup_logger

from operate.exceptions import PackageServiceConfigError
from operate.operate_types import (
    AgentIssue,
    DeclaredPrestartCheck,
    PrestartCheckResult,
    PrestartCheckStatus,
)
from operate.services.deployment_runner import inject_runtime_ca_bundle
from operate.services.service import Service, agent_environment
from operate.services.service_env import service_yaml_documents

PRESTART_CHECK_KEY = "prestart_check"  # under the service document's `deployment`
# Seconds, per request and for the whole check; hosts are probed in parallel.
HOST_PROBE_TIMEOUT = 10
# No backoff: a dropped connection usually clears at once, and a wait eats the 10 s deadline.
HOST_PROBE_RETRIES = 2

logger = setup_logger(name="operate.prestart_check")


class PrestartCheckError(Exception):
    """The prestart check could not complete."""


def _result(
    status: PrestartCheckStatus, issues: t.Optional[t.List[AgentIssue]] = None
) -> PrestartCheckResult:
    return PrestartCheckResult(status=status, issues=issues or [])


def _logged_outcome(
    service: Service, result: PrestartCheckResult, detail: str = ""
) -> PrestartCheckResult:
    logger.info(
        f"Prestart check of {service.service_config_id}: {result['status'].value}{detail}"
    )
    return result


def _is_non_empty_str(value: t.Any) -> bool:
    return isinstance(value, str) and bool(value)


def declared_prestart_check(service: Service) -> t.Optional[DeclaredPrestartCheck]:
    """The check the package declares under `deployment.prestart_check`, env applied; None when it declares none.

    :raises PrestartCheckError: when the service.yaml can't be read or the block is malformed.
    """
    try:
        service_document, *_ = service_yaml_documents(service.package_absolute_path)
    except PackageServiceConfigError as e:
        raise PrestartCheckError(f"cannot read the service.yaml: {e!r}") from e
    if not isinstance(service_document, dict):
        raise PrestartCheckError(
            f"the service document is not a mapping: {service_document!r}"
        )
    deployment = service_document.get("deployment")
    if not isinstance(deployment, dict) or PRESTART_CHECK_KEY not in deployment:
        return None
    block = deployment[PRESTART_CHECK_KEY]
    if not isinstance(block, dict):
        raise PrestartCheckError(f"{PRESTART_CHECK_KEY} is not a mapping: {block!r}")
    # Pearl sends values it computes at deploy as empty strings before then; let the declared defaults apply.
    env = {
        name: value
        for name, value in agent_environment(service, os.environ).items()
        if value != ""
    }
    try:
        hosts = apply_env_variables(block.get("hosts"), env)
    except ValueError as e:  # a placeholder with no value and no default
        raise PrestartCheckError(f"cannot resolve the declared hosts: {e!r}") from e
    issue = block.get("issue")
    if not (
        isinstance(hosts, list)
        and hosts
        and all(_is_non_empty_str(host) for host in hosts)
        and isinstance(issue, dict)
        and all(
            _is_non_empty_str(issue.get(key))
            for key in ("code", "title", "description")
        )
    ):
        raise PrestartCheckError(f"malformed {PRESTART_CHECK_KEY}: {block!r}")
    return DeclaredPrestartCheck(
        hosts=hosts,
        issue=AgentIssue(
            code=issue["code"], title=issue["title"], description=issue["description"]
        ),
    )


def _is_reachable(url: str, ca_bundle: t.Union[str, bool], deadline: float) -> bool:
    """Whether a host answers at all before the deadline; any HTTP status counts as an answer."""
    for attempt in range(1 + HOST_PROBE_RETRIES):
        timeout = min(HOST_PROBE_TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            logger.warning(f"Host {url}: deadline reached before a retry")
            return False
        try:
            requests.head(
                url,
                timeout=timeout,
                allow_redirects=False,
                verify=ca_bundle,
            )
            return True
        except (
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
            requests.exceptions.InvalidURL,
        ):
            # A bad host is a config fault, not the network: let the check report error.
            raise
        except (requests.exceptions.Timeout, requests.exceptions.SSLError) as e:
            logger.warning(f"Host {url} did not answer: {e!r}")
            return False
        except requests.exceptions.ConnectionError as e:
            logger.warning(
                f"Host {url} dropped the connection (attempt {attempt + 1}): {e!r}"
            )
        except requests.exceptions.RequestException as e:
            logger.warning(f"Host {url} did not answer: {e!r}")
            return False
    logger.warning(f"Host {url} unreachable after {1 + HOST_PROBE_RETRIES} attempts")
    return False


def run_prestart_check(service: Service) -> PrestartCheckResult:
    """Check that the hosts the service's package declares answer; launches nothing.

    Never raises: anything that keeps the check from completing is an ``error``.
    """
    try:
        declared = declared_prestart_check(service)
        if declared is None:
            return _logged_outcome(
                service,
                _result(PrestartCheckStatus.NOT_SUPPORTED),
                f" (no deployment.{PRESTART_CHECK_KEY} declared)",
            )
        hosts = declared["hosts"]
        env = inject_runtime_ca_bundle(agent_environment(service, os.environ))
        ca_bundle: t.Union[str, bool] = env.get("REQUESTS_CA_BUNDLE") or True
        deadline = time.monotonic() + HOST_PROBE_TIMEOUT
        executor = ThreadPoolExecutor(max_workers=len(hosts))
        try:
            futures = {
                executor.submit(_is_reachable, url, ca_bundle, deadline): url
                for url in hosts
            }
            # requests times connect and each read apart and DNS not at all, so bound the whole check here.
            done, pending = wait(futures, timeout=HOST_PROBE_TIMEOUT)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        for future in pending:
            logger.warning(
                f"Host {futures[future]} did not answer within {HOST_PROBE_TIMEOUT} s"
            )
        reachable = [future.result() for future in done] + [False] * len(pending)
    except Exception:  # pylint: disable=broad-except
        logger.exception(
            f"Prestart check of {service.service_config_id} could not complete"
        )
        return _result(PrestartCheckStatus.ERROR)
    result = (
        _result(PrestartCheckStatus.PASSED)
        if all(reachable)
        else _result(PrestartCheckStatus.FAILED, [declared["issue"]])
    )
    return _logged_outcome(service, result)
