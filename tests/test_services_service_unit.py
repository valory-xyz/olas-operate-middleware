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

"""Unit tests for operate/services/service.py – no IPFS / Docker / blockchain required."""

import json
import os
import time
import typing as t
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest
from autonomy.deploy.constants import (
    AGENT_KEYS_DIR,
    BENCHMARKS_DIR,
    LOG_DIR,
    PERSISTENT_DATA_DIR,
    TM_STATE_DIR,
    VENVS_DIR,
)

from operate.constants import (
    AGENT_PERSISTENT_STORAGE_ENV_VAR,
    FEED_JSONL,
    HEALTHCHECK_JSON,
)
from operate.services.service import (
    AGENT_TYPE_IDS,
    SERVICE_CONFIG_PREFIX,
    Service,
    mkdirs,
)

from tests.stored_files import write_agent

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_service(path: Path, env_variables: t.Optional[t.Dict] = None) -> Service:
    """Create a minimal Service instance without loading from disk."""
    svc = object.__new__(Service)
    svc.path = path
    svc.env_variables = env_variables or {}
    return svc  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# mkdirs
# ---------------------------------------------------------------------------


class TestMkdirs:
    """Tests for the mkdirs() helper function (lines 132-146)."""

    def test_creates_build_directory(self, tmp_path: Path) -> None:
        """Test that mkdirs creates the top-level build directory."""
        build_dir = tmp_path / "build"
        mkdirs(build_dir)
        assert build_dir.exists()

    def test_creates_persistent_data_subdirectories(self, tmp_path: Path) -> None:
        """Test that mkdirs creates all required persistent data sub-directories."""
        build_dir = tmp_path / "build"
        mkdirs(build_dir)
        assert (build_dir / PERSISTENT_DATA_DIR).exists()
        assert (build_dir / PERSISTENT_DATA_DIR / LOG_DIR).exists()
        assert (build_dir / PERSISTENT_DATA_DIR / TM_STATE_DIR).exists()
        assert (build_dir / PERSISTENT_DATA_DIR / BENCHMARKS_DIR).exists()
        assert (build_dir / PERSISTENT_DATA_DIR / VENVS_DIR).exists()
        assert (build_dir / AGENT_KEYS_DIR).exists()

    def test_accepts_existing_build_directory(self, tmp_path: Path) -> None:
        """Test that mkdirs works when the build directory already exists."""
        build_dir = tmp_path / "build"
        build_dir.mkdir()
        mkdirs(build_dir)  # should not raise
        assert build_dir.exists()

    def test_ignores_chown_permission_errors(self, tmp_path: Path) -> None:
        """Test that mkdirs ignores os.chown PermissionError/AttributeError."""
        build_dir = tmp_path / "build"

        with patch(
            "operate.services.service.os.chown",
            side_effect=PermissionError,
            create=True,
        ):
            mkdirs(build_dir)

        assert (build_dir / PERSISTENT_DATA_DIR).exists()
        assert (build_dir / AGENT_KEYS_DIR).exists()


# ---------------------------------------------------------------------------
# Service.determine_agent_id
# ---------------------------------------------------------------------------


class TestDetermineAgentId:
    """Tests for Service.determine_agent_id (lines 812-821)."""

    def test_mech_name_returns_mech_id(self) -> None:
        """Test that service names containing 'mech' return mech agent ID."""
        assert Service.determine_agent_id("Mech Agent") == AGENT_TYPE_IDS["mech"]
        assert Service.determine_agent_id("MECH_SERVICE") == AGENT_TYPE_IDS["mech"]

    def test_optimus_name_returns_optimus_id(self) -> None:
        """Test that service names containing 'optimus' return optimus agent ID."""
        assert Service.determine_agent_id("Optimus Prime") == AGENT_TYPE_IDS["optimus"]
        assert (
            Service.determine_agent_id("OPTIMUS_SERVICE") == AGENT_TYPE_IDS["optimus"]
        )

    def test_modius_name_returns_modius_id(self) -> None:
        """Test that service names containing 'modius' return modius agent ID."""
        assert Service.determine_agent_id("Modius Service") == AGENT_TYPE_IDS["modius"]

    def test_unknown_name_falls_back_to_trader_id(self) -> None:
        """Test that unrecognised names return the trader agent ID."""
        assert Service.determine_agent_id("My Custom Agent") == AGENT_TYPE_IDS["trader"]
        assert Service.determine_agent_id("") == AGENT_TYPE_IDS["trader"]


# ---------------------------------------------------------------------------
# Service.store
# ---------------------------------------------------------------------------


class TestStore:
    """Tests for Service.store()."""

    def test_refused_replace_raises(self, tmp_path: Path) -> None:
        """A minted token must not go on with its id in memory only."""
        config = write_agent(tmp_path)
        before = config.read_bytes()
        service = Service.load(config.parent)
        service.description = "changed"
        with (
            patch("operate.utils.os.replace", side_effect=PermissionError("in use")),
            pytest.raises(PermissionError, match="in use"),
        ):
            service.store()
        assert config.read_bytes() == before


# ---------------------------------------------------------------------------
# Service.get_new_service_config_id
# ---------------------------------------------------------------------------


class TestGetNewServiceConfigId:
    """Tests for Service.get_new_service_config_id (lines 979-985)."""

    def test_returns_string_with_prefix(self, tmp_path: Path) -> None:
        """Test that the returned ID starts with the expected prefix."""
        service_id = Service.get_new_service_config_id(tmp_path / "dummy_id")
        assert service_id.startswith(SERVICE_CONFIG_PREFIX)

    def test_returned_path_does_not_exist(self, tmp_path: Path) -> None:
        """Test that the returned ID corresponds to a non-existent path."""
        dummy = tmp_path / "dummy_id"
        service_id = Service.get_new_service_config_id(dummy)
        assert not (dummy.parent / service_id).exists()

    def test_unique_ids_across_calls(self, tmp_path: Path) -> None:
        """Test that successive calls return different IDs."""
        dummy = tmp_path / "dummy_id"
        ids = {Service.get_new_service_config_id(dummy) for _ in range(5)}
        assert len(ids) == 5


# ---------------------------------------------------------------------------
# Service.get_latest_healthcheck
# ---------------------------------------------------------------------------


class TestGetLatestHealthcheck:
    """Tests for Service.get_latest_healthcheck (lines 988-998)."""

    def test_returns_empty_dict_when_file_missing(self, tmp_path: Path) -> None:
        """Test that an empty dict is returned when healthcheck.json is absent."""
        svc = _make_service(tmp_path)
        result = svc.get_latest_healthcheck()
        assert result == {}

    def test_returns_parsed_json_when_file_exists(self, tmp_path: Path) -> None:
        """Test that the healthcheck JSON is returned when the file exists."""
        payload = {"status": "healthy", "count": 3}
        (tmp_path / HEALTHCHECK_JSON).write_text(json.dumps(payload), encoding="utf-8")
        svc = _make_service(tmp_path)
        result = svc.get_latest_healthcheck()
        assert {k: v for k, v in result.items() if k != "age_seconds"} == payload
        assert "age_seconds" in result

    def test_reports_the_age_of_the_snapshot(self, tmp_path: Path) -> None:
        """The agent only refreshes this file while alive, so its age is liveness.

        A crash-looping agent leaves the round list captured just before it
        died; without the age, that reads exactly like a live one.
        """
        healthcheck_json = tmp_path / HEALTHCHECK_JSON
        healthcheck_json.write_text(json.dumps({"rounds": ["a"]}), encoding="utf-8")
        os.utime(healthcheck_json, (time.time() - 300, time.time() - 300))
        svc = _make_service(tmp_path)

        assert svc.get_latest_healthcheck()["age_seconds"] == pytest.approx(300, abs=5)

    def test_age_is_never_negative(self, tmp_path: Path) -> None:
        """Clock skew must not produce a snapshot from the future."""
        healthcheck_json = tmp_path / HEALTHCHECK_JSON
        healthcheck_json.write_text(json.dumps({"rounds": ["a"]}), encoding="utf-8")
        os.utime(healthcheck_json, (time.time() + 300, time.time() + 300))
        svc = _make_service(tmp_path)

        assert svc.get_latest_healthcheck()["age_seconds"] == 0.0

    def test_empty_snapshot_carries_no_age(self, tmp_path: Path) -> None:
        """An empty snapshot has no round list to age, and the docs say so."""
        (tmp_path / HEALTHCHECK_JSON).write_text("{}", encoding="utf-8")
        svc = _make_service(tmp_path)

        assert svc.get_latest_healthcheck() == {}

    def test_non_dict_snapshot_is_returned_untouched(self, tmp_path: Path) -> None:
        """A snapshot that is not an object must not raise out of a read endpoint."""
        (tmp_path / HEALTHCHECK_JSON).write_text("[1, 2]", encoding="utf-8")
        svc = _make_service(tmp_path)

        assert svc.get_latest_healthcheck() == [1, 2]

    def test_returns_error_dict_on_invalid_json(self, tmp_path: Path) -> None:
        """Test that an error dict is returned when healthcheck.json is malformed."""
        (tmp_path / HEALTHCHECK_JSON).write_text("not-valid-json", encoding="utf-8")
        svc = _make_service(tmp_path)
        result = svc.get_latest_healthcheck()
        assert "error" in result


# ---------------------------------------------------------------------------
# Service.remove_latest_healthcheck
# ---------------------------------------------------------------------------


class TestRemoveLatestHealthcheck:
    """Tests for Service.remove_latest_healthcheck (lines 1001-1008)."""

    def test_deletes_existing_healthcheck_file(self, tmp_path: Path) -> None:
        """Test that an existing healthcheck.json is deleted."""
        hc_path = tmp_path / HEALTHCHECK_JSON
        hc_path.write_text("{}", encoding="utf-8")
        assert hc_path.exists()
        svc = _make_service(tmp_path)
        svc.remove_latest_healthcheck()
        assert not hc_path.exists()

    def test_no_error_when_file_absent(self, tmp_path: Path) -> None:
        """Test that no error is raised when healthcheck.json does not exist."""
        svc = _make_service(tmp_path)
        svc.remove_latest_healthcheck()  # should not raise


# ---------------------------------------------------------------------------
# Service.get_agent_performance
# ---------------------------------------------------------------------------


class TestGetAgentPerformance:
    """Tests for Service.get_agent_performance (lines 1010-1043)."""

    def test_returns_default_dict_when_no_file(self, tmp_path: Path) -> None:
        """Test that defaults are returned when agent_performance.json is absent."""
        svc = _make_service(
            tmp_path,
            env_variables={AGENT_PERSISTENT_STORAGE_ENV_VAR: {"value": str(tmp_path)}},
        )
        result = svc.get_agent_performance()
        assert result["timestamp"] is None
        assert result["metrics"] == []
        assert result["last_activity"] is None
        assert result["last_chat_message"] is None

    def test_reads_and_merges_performance_file(self, tmp_path: Path) -> None:
        """Test that agent_performance.json data is merged into the defaults."""
        perf_data = {
            "timestamp": 1234567890,
            "metrics": [{"name": "trades", "value": 5}],
        }
        (tmp_path / "agent_performance.json").write_text(
            json.dumps(perf_data), encoding="utf-8"
        )
        svc = _make_service(
            tmp_path,
            env_variables={AGENT_PERSISTENT_STORAGE_ENV_VAR: {"value": str(tmp_path)}},
        )
        result = svc.get_agent_performance()
        assert result["timestamp"] == 1234567890
        assert result["metrics"] == [{"name": "trades", "value": 5}]

    def test_returns_defaults_on_invalid_json(self, tmp_path: Path) -> None:
        """Test that defaults are returned when agent_performance.json is malformed."""
        (tmp_path / "agent_performance.json").write_text(
            "invalid-json", encoding="utf-8"
        )
        svc = _make_service(
            tmp_path,
            env_variables={AGENT_PERSISTENT_STORAGE_ENV_VAR: {"value": str(tmp_path)}},
        )
        result = svc.get_agent_performance()
        assert result["timestamp"] is None

    def test_returns_defaults_on_non_dict_root(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test that defaults are returned when agent_performance.json root is not dict."""
        (tmp_path / "agent_performance.json").write_text(
            json.dumps([1, 2, 3]), encoding="utf-8"
        )
        svc = _make_service(
            tmp_path,
            env_variables={AGENT_PERSISTENT_STORAGE_ENV_VAR: {"value": str(tmp_path)}},
        )
        result = svc.get_agent_performance()
        assert result["timestamp"] is None

    def test_env_variable_missing_uses_cwd_fallback(self, tmp_path: Path) -> None:
        """Test that missing STORE_PATH env var falls back to current directory."""
        svc = _make_service(tmp_path, env_variables={})
        result = svc.get_agent_performance()
        # Should not raise; just returns defaults if file not found in cwd
        assert "timestamp" in result
        assert "metrics" in result


def _feed_line(entry_id: int) -> str:
    """Return a feed.jsonl line for a message entry."""
    entry = {
        "id": entry_id,
        "ts": 1_700_000_000 + entry_id,
        "kind": "message",
        "role": "user",
        "text": f"message {entry_id}",
    }
    return json.dumps(entry) + "\n"


class TestGetFeedPage:
    """Paging by `before` and `limit`, skipping lines that are not entries."""

    @staticmethod
    def _service(store_path: Path) -> Service:
        return _make_service(
            store_path,
            env_variables={
                AGENT_PERSISTENT_STORAGE_ENV_VAR: {"value": str(store_path)}
            },
        )

    @staticmethod
    def _write_feed(store_path: Path, content: str) -> None:
        (store_path / FEED_JSONL).write_text(content, encoding="utf-8")

    @staticmethod
    def _ids(page: t.Dict[str, t.Any]) -> t.List[int]:
        return [entry["id"] for entry in page["entries"]]

    def test_missing_file_returns_empty_page(self, tmp_path: Path) -> None:
        """A service whose agent has not written the feed yet has an empty page."""
        page = self._service(tmp_path).get_feed_page()
        assert page == {"entries": [], "has_more": False}

    def test_returns_newest_entries_oldest_first(self, tmp_path: Path) -> None:
        """Without `before`, the newest `limit` entries come back oldest first."""
        self._write_feed(tmp_path, "".join(_feed_line(i) for i in range(1, 6)))
        page = self._service(tmp_path).get_feed_page(limit=3)
        assert self._ids(page) == [3, 4, 5]
        assert page["has_more"] is True
        assert page["entries"][-1] == json.loads(_feed_line(5))

    def test_whole_feed_fits_in_page(self, tmp_path: Path) -> None:
        """No older entry exists when the page holds the whole feed."""
        self._write_feed(tmp_path, "".join(_feed_line(i) for i in range(1, 4)))
        page = self._service(tmp_path).get_feed_page(limit=3)
        assert self._ids(page) == [1, 2, 3]
        assert page["has_more"] is False

    def test_before_returns_older_entries(self, tmp_path: Path) -> None:
        """`before` returns only entries with a smaller id."""
        self._write_feed(tmp_path, "".join(_feed_line(i) for i in range(1, 11)))
        svc = self._service(tmp_path)

        page = svc.get_feed_page(before=6, limit=3)
        assert self._ids(page) == [3, 4, 5]
        assert page["has_more"] is True

        page = svc.get_feed_page(before=3, limit=3)
        assert self._ids(page) == [1, 2]
        assert page["has_more"] is False

        page = svc.get_feed_page(before=1, limit=3)
        assert page == {"entries": [], "has_more": False}

    def test_pages_across_block_boundaries(self, tmp_path: Path) -> None:
        """Paging with `before` reads the whole feed when lines span many blocks."""
        self._write_feed(tmp_path, "".join(_feed_line(i) for i in range(1, 51)))
        svc = self._service(tmp_path)
        collected: t.List[int] = []
        before: t.Optional[int] = None
        with patch("operate.services.service.FEED_READ_BLOCK_SIZE", 7):
            for _ in range(10):
                page = svc.get_feed_page(before=before, limit=7)
                collected = self._ids(page) + collected
                if not page["has_more"]:
                    break
                before = page["entries"][0]["id"]
            else:
                pytest.fail("paging did not reach the first entry")
        assert collected == list(range(1, 51))

    def test_skips_cut_last_line(self, tmp_path: Path) -> None:
        """A line the agent is still appending is skipped, not an error."""
        self._write_feed(
            tmp_path,
            _feed_line(1) + _feed_line(2) + _feed_line(3)[:20],
        )
        page = self._service(tmp_path).get_feed_page()
        assert self._ids(page) == [1, 2]
        assert page["has_more"] is False

    def test_skips_lines_that_are_not_entries(self, tmp_path: Path) -> None:
        """Lines that are not JSON objects with an integer id are skipped."""
        self._write_feed(
            tmp_path,
            _feed_line(1)
            + "not json\n"
            + "[1, 2]\n"
            + json.dumps({"id": "2"})
            + "\n"
            + json.dumps({"id": True})
            + "\n"
            + json.dumps({"text": "no id"})
            + "\n"
            + "\n"
            + _feed_line(2),
        )
        page = self._service(tmp_path).get_feed_page()
        assert self._ids(page) == [1, 2]

    @pytest.mark.parametrize(
        "constant", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"]
    )
    def test_skips_lines_with_non_standard_constants(
        self, tmp_path: Path, constant: str
    ) -> None:
        """A line the response could not serialise is skipped like any other."""
        self._write_feed(
            tmp_path,
            _feed_line(1) + f'{{"id": 2, "value": {constant}}}\n' + _feed_line(3),
        )
        page = self._service(tmp_path).get_feed_page()
        assert self._ids(page) == [1, 3]

    def test_skips_deeply_nested_lines(self, tmp_path: Path) -> None:
        """A line nested too deep for the JSON parser is skipped like any other."""
        self._write_feed(
            tmp_path,
            _feed_line(1) + "[" * 100_000 + "]" * 100_000 + "\n" + _feed_line(3),
        )
        page = self._service(tmp_path).get_feed_page()
        assert self._ids(page) == [1, 3]

    def test_skips_lines_with_lone_surrogates(self, tmp_path: Path) -> None:
        """A line holding an unpaired surrogate escape is skipped like any other."""
        self._write_feed(
            tmp_path,
            _feed_line(1) + '{"id": 2, "title": "\\ud83d"}\n' + _feed_line(3),
        )
        page = self._service(tmp_path).get_feed_page()
        assert self._ids(page) == [1, 3]

    def test_has_more_ignores_unparseable_older_lines(self, tmp_path: Path) -> None:
        """`has_more` is only set when an older parseable entry exists."""
        self._write_feed(tmp_path, "garbage\n" + _feed_line(1) + _feed_line(2))
        page = self._service(tmp_path).get_feed_page(limit=2)
        assert self._ids(page) == [1, 2]
        assert page["has_more"] is False

    def test_reads_feed_whatever_the_deployment_status(self, tmp_path: Path) -> None:
        """A stopped agent's feed is read without looking at its deployment."""
        self._write_feed(tmp_path, _feed_line(1))
        svc = self._service(tmp_path)
        with patch.object(
            Service,
            "deployment",
            new_callable=PropertyMock,
            side_effect=AssertionError("deployment must not be read"),
        ):
            page = svc.get_feed_page()
        assert self._ids(page) == [1]
