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
"""Check, before a start, what the agent needs from this machine's network."""

import os
import time
import typing as t
from concurrent.futures import ThreadPoolExecutor, wait

import requests
from aea.helpers.env_vars import apply_env_variables
from aea.helpers.logging import setup_logger

from operate.exceptions import PackageServiceConfigError
from operate.operate_types import AgentIssue, PrestartCheckResult, PrestartCheckStatus
from operate.services.deployment_runner import inject_runtime_ca_bundle
from operate.services.service import Service, agent_environment
from operate.services.service_env import service_overrides

POLYMARKET_CONNECTION = "valory/polymarket_client"
# Mirrors trader's polymarket_hosts (pyinstaller/prestart_check.py); keep the two in sync.
DEFAULT_CLOB_HOST = "https://clob.polymarket.com"
DATA_API_BASE_URL = "https://data-api.polymarket.com"
GAMMA_API_BASE_URL = "https://gamma-api.polymarket.com"
# Seconds, per request and for the whole check; hosts are probed in parallel.
POLYMARKET_PROBE_TIMEOUT = 10
# No backoff: a dropped connection usually clears at once, and a wait eats the 10 s deadline.
POLYMARKET_PROBE_RETRIES = 2

POLYMARKET_UNREACHABLE = AgentIssue(
    code="polymarket_unreachable",
    title="Can't reach Polymarket",
    description=(
        "Polystrat can't connect to Polymarket's trading service from this "
        "network, so it can't place bets. Start the agent again once "
        "Polymarket is reachable from this network."
    ),
)

logger = setup_logger(name="operate.prestart_check")


class PrestartCheckError(Exception):
    """The prestart check could not complete."""


def _result(
    status: PrestartCheckStatus, issues: t.Optional[t.List[AgentIssue]] = None
) -> PrestartCheckResult:
    return PrestartCheckResult(status=status, issues=issues or [])


def polymarket_hosts(service: Service) -> t.List[str]:
    """The Polymarket hosts the service calls; [] when it doesn't trade on Polymarket.

    :raises PrestartCheckError: when the service package config can't be read.
    """
    env = agent_environment(service, os.environ)
    try:
        for override in service_overrides(service.package_absolute_path):
            if not str(override.get("public_id", "")).startswith(
                f"{POLYMARKET_CONNECTION}:"
            ):
                continue
            raw = override.get("config", {})
            # Only these two: Pearl passes values it computes at deploy as empty strings before then.
            config = apply_env_variables(
                {
                    key: raw[key]
                    for key in ("is_running_on_polymarket", "host")
                    if key in raw
                },
                env,
            )
            if not config.get("is_running_on_polymarket"):
                return []
            return [
                config.get("host") or DEFAULT_CLOB_HOST,
                DATA_API_BASE_URL,
                GAMMA_API_BASE_URL,
            ]
    except (PackageServiceConfigError, AttributeError, TypeError, ValueError) as e:
        raise PrestartCheckError(
            f"cannot read the service.yaml of {service.package_absolute_path}: {e!r}"
        ) from e
    return []


def _is_reachable(url: str, ca_bundle: t.Union[str, bool], deadline: float) -> bool:
    """Whether a host answers at all before the deadline; any HTTP status counts as an answer."""
    for attempt in range(1 + POLYMARKET_PROBE_RETRIES):
        timeout = min(POLYMARKET_PROBE_TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            logger.warning(f"Polymarket host {url}: deadline reached before a retry")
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
            logger.warning(f"Polymarket host {url} did not answer: {e!r}")
            return False
        except requests.exceptions.ConnectionError as e:
            logger.warning(
                f"Polymarket host {url} dropped the connection "
                f"(attempt {attempt + 1}): {e!r}"
            )
        except requests.exceptions.RequestException as e:
            logger.warning(f"Polymarket host {url} did not answer: {e!r}")
            return False
    logger.warning(
        f"Polymarket host {url} unreachable after "
        f"{1 + POLYMARKET_PROBE_RETRIES} attempts"
    )
    return False


def run_prestart_check(service: Service) -> PrestartCheckResult:
    """Check that the hosts a Polymarket service calls answer; launches nothing.

    Never raises: anything that keeps the check from completing is an ``error``.
    """
    try:
        hosts = polymarket_hosts(service)
        if not hosts:
            return _result(PrestartCheckStatus.NOT_SUPPORTED)
        env = inject_runtime_ca_bundle(agent_environment(service, os.environ))
        ca_bundle: t.Union[str, bool] = env.get("REQUESTS_CA_BUNDLE") or True
        deadline = time.monotonic() + POLYMARKET_PROBE_TIMEOUT
        executor = ThreadPoolExecutor(max_workers=len(hosts))
        try:
            futures = {
                executor.submit(_is_reachable, url, ca_bundle, deadline): url
                for url in hosts
            }
            # requests times connect and each read apart and DNS not at all, so bound the whole check here.
            done, pending = wait(futures, timeout=POLYMARKET_PROBE_TIMEOUT)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        for future in pending:
            logger.warning(
                f"Polymarket host {futures[future]} did not answer within "
                f"{POLYMARKET_PROBE_TIMEOUT} s"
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
        else _result(PrestartCheckStatus.FAILED, [POLYMARKET_UNREACHABLE])
    )
    logger.info(
        f"Prestart check of {service.service_config_id}: {result['status'].value}"
    )
    return result
