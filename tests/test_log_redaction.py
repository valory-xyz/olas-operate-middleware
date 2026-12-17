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

"""Tests for redaction of the middleware's output and the request summary line."""

import asyncio
import io
import json
import logging
import sys
import traceback
import typing as t
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import operate
from operate import redaction
from operate.cli import OperateApp, qs_start
from operate.keys import KeysManager
from operate.operate_http.launch import read_launch_config
from operate.operate_http.request_log import RequestSummaryMiddleware, UNMATCHED_ROUTE
from operate.operate_types import LedgerType
from operate.redaction import (
    HeldValueRegistry,
    KEY_SECRET_KIND,
    PRIVATE_KEY_KIND,
    RedactingFilter,
    RedactingStream,
    UNPARSEABLE,
    install_redaction,
    redact,
    register_held_value,
)
from operate.services.service import Service
from operate.wallet.master import EthereumMasterWallet

# Fake values only: none of these is or was ever a real secret.
HELD_HEX = "0123456789abcdef" * 4
SEED_12 = "legal winner thank year wave sausage worth useful legal winner thank yellow"
SEED_24 = (
    "letter advice cage absurd amount doctor acoustic avoid "
    "letter advice cage absurd amount doctor acoustic avoid "
    "letter advice cage absurd amount doctor acoustic bless"
)
TX_HASH = "0x" + "5e" * 32
ADDRESS = "0x" + "Ab" * 20
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.ZmFrZS1zaWduYXR1cmU"
SEED_PHRASE_MARKER = "[REDACTED:seed_phrase]"
PRIVATE_KEY_MARKER = "[REDACTED:private_key]"
TOKEN_MARKER = "[REDACTED:token]"  # nosec B105
VECTORS_PATH = Path(operate.__file__).parent / "data" / "redaction_vectors.json"


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> HeldValueRegistry:
    """An empty held-value registry for each test."""
    fresh = HeldValueRegistry()
    monkeypatch.setattr(redaction, "_REGISTRY", fresh)
    return fresh


@pytest.fixture
def isolated_output(
    monkeypatch: pytest.MonkeyPatch,
) -> t.Iterator[t.Callable[[], t.Tuple[io.StringIO, io.StringIO]]]:
    """Swaps in fresh stdout/stderr when called, and restores the root handlers after.

    Called from the test body: pytest's capture replaces the streams between setup and call.
    """
    root = logging.getLogger()
    saved_handlers = root.handlers[:]

    def isolate() -> t.Tuple[io.StringIO, io.StringIO]:
        stdout, stderr = io.StringIO(), io.StringIO()
        monkeypatch.setattr(sys, "stdout", stdout)
        monkeypatch.setattr(sys, "stderr", stderr)
        root.handlers = []
        return stdout, stderr

    try:
        yield isolate
    finally:
        root.handlers = saved_handlers


def _record(calls: t.List[str], name: str, result: t.Any = None) -> t.Any:
    calls.append(name)
    return result


def _logger_writing_to(stream: io.StringIO, name: str) -> logging.Logger:
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    handler.addFilter(RedactingFilter())
    logger = logging.getLogger(name)
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    return logger


class TestRules:
    """The redaction rules."""

    def test_seed_phrase_12_words_redacted(self) -> None:
        """A 12-word BIP-39 phrase is replaced."""
        assert (
            redact(f"restored from {SEED_12}") == f"restored from {SEED_PHRASE_MARKER}"
        )

    @pytest.mark.parametrize("length", [15, 18, 21, 24])
    def test_seed_phrase_lengths(self, length: int) -> None:
        """15, 18, 21 and 24 words are replaced too."""
        phrase = " ".join(SEED_24.split()[:length])
        assert redact(f"words: {phrase}.") == f"words: {SEED_PHRASE_MARKER}."

    @pytest.mark.parametrize(
        "text",
        [
            " ".join(SEED_12.split()[:11]),
            f"{SEED_12} zoo",
            SEED_12.replace("sausage", "sausages"),
            SEED_12.replace("wave ", "wave, "),
            "The agent could not reach the RPC, retrying in five seconds",
        ],
    )
    def test_seed_phrase_near_misses_kept(self, text: str) -> None:
        """11 or 13 BIP-39 words, an off-list word, or ordinary text are kept."""
        assert redact(text) == text

    def test_held_agent_key_any_form(self, tmp_path: Path) -> None:
        """An agent key the middleware creates is redacted with or without 0x, in any case."""
        keys_manager = KeysManager(path=tmp_path, logger=MagicMock(), password=None)
        address = keys_manager.create()
        private_key = keys_manager.get(address).private_key
        digits = private_key[2:] if private_key.startswith("0x") else private_key

        for form in (f"0x{digits}", digits, digits.upper(), f"0x{digits.lower()}"):
            assert redact(f"agent key {form} loaded") == (
                f"agent key {PRIVATE_KEY_MARKER} loaded"
            )

    def test_labelled_private_key_redacted(self) -> None:
        """A 64-hex value after a key label is redacted though not held."""
        assert redact(f"private_key=0x{'1f' * 32}") == (
            f"private_key={PRIVATE_KEY_MARKER}"
        )

    def test_tx_hash_kept(self) -> None:
        """An unlabelled 64-hex value is kept."""
        assert redact(f"tx sent: {TX_HASH}") == f"tx sent: {TX_HASH}"

    def test_address_kept(self) -> None:
        """A wallet address is kept, also under a token name."""
        for text in (f"Master Safe {ADDRESS}", f"staking_token={ADDRESS}"):
            assert redact(text) == text

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Bearer fake.bearer-01", f"Bearer {TOKEN_MARKER}"),
            (f"jwt {JWT}", f"jwt {TOKEN_MARKER}"),
            ('{"api_key": "fake-api"}', f'{{"api_key": "{TOKEN_MARKER}"}}'),
            ("password=fake-pass", f"password={TOKEN_MARKER}"),
        ],
    )
    def test_token_shapes_redacted(self, text: str, expected: str) -> None:
        """Bearer tokens, JWTs and values under secret names are redacted."""
        assert redact(text) == expected

    @pytest.mark.parametrize("value", ["", None, 42])
    def test_empty_or_non_text_value_not_held(self, value: t.Any) -> None:
        """Registering an empty or non-text value holds nothing and does not raise."""
        register_held_value(value, "password")
        assert redact("plain text") == "plain text"

    def test_longer_held_value_wins_over_one_it_contains(self) -> None:
        """A held value inside a longer one does not split the longer one."""
        register_held_value("fake-pass-0001", "password")
        register_held_value("fake-pass-0001-extra", "env:API_KEY")
        assert redact("v fake-pass-0001-extra") == "v [REDACTED:env:API_KEY]"

    @pytest.mark.parametrize(
        ("value", "anywhere"), [("seven77", False), ("eight888", True)]
    )
    def test_env_value_length_floor(self, value: str, anywhere: bool) -> None:
        """User env values of 8+ characters are redacted anywhere, shorter ones only after their name."""
        register_held_value(value, "env:MODE")
        expected = "x [REDACTED:env:MODE]" if anywhere else f"x {value}"
        assert redact(f"x {value}") == expected
        assert redact(f"MODE={value}") == "MODE=[REDACTED:env:MODE]"

    def test_env_value_that_is_an_address_kept(self) -> None:
        """A user env value that is an address stays visible."""
        register_held_value(ADDRESS, "env:PRIORITY_MECH_ADDRESS")
        assert redact(f"mech {ADDRESS}") == f"mech {ADDRESS}"

    def test_key_secret_registered(self) -> None:
        """A registered key secret is redacted as such."""
        register_held_value("fake-key-secret-01", KEY_SECRET_KIND)
        assert redact("secret fake-key-secret-01") == "secret [REDACTED:key_secret]"

    def test_user_env_value_redacted(self) -> None:
        """A user env value of 8+ characters is redacted wherever it appears."""
        service = MagicMock(spec=Service)
        service.env_variables = {
            "GENAI_API_KEY": {"value": "fake-genai-0001", "provision_type": "user"},
            "SERVICE_ID": {"value": "fixed-value-0001", "provision_type": "fixed"},
        }
        Service.register_user_env_values(service)

        assert redact("calling with fake-genai-0001 and fixed-value-0001") == (
            "calling with [REDACTED:env:GENAI_API_KEY] and fixed-value-0001"
        )

    def test_short_env_value_only_after_name(self) -> None:
        """A short user env value is redacted only after its own name."""
        register_held_value("true", "env:USE_X402")
        assert redact('USE_X402=true, {"USE_X402": "true"}, healthy: true') == (
            "USE_X402=[REDACTED:env:USE_X402], "
            '{"USE_X402": "[REDACTED:env:USE_X402]"}, healthy: true'
        )

    def test_redaction_vectors(self) -> None:
        """Every shipped vector turns its input into its expected output."""
        vectors = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
        for held in vectors["held"]:
            register_held_value(held["value"], held["kind"])

        failures = [
            case["name"]
            for case in vectors["cases"]
            if redact(case["input"]) != case["expected"]
        ]

        assert vectors["cases"]
        assert not failures


class TestRegistration:
    """Values are registered where the middleware learns them."""

    def test_launch_token_registered(self) -> None:
        """The launch token read from stdin is redacted afterwards."""
        line = (
            '{"token": "fake-launch-0001", "allowed_origin": "http://localhost:3000"}\n'
        )
        read_launch_config(io.StringIO(line))
        assert redact("auth fake-launch-0001") == f"auth {TOKEN_MARKER}"

    def test_password_registered_on_login(self, test_operate: t.Any) -> None:
        """The account password set after login is redacted."""
        test_operate.password = "fake-login-pass-01"  # nosec B105
        assert redact("pw fake-login-pass-01") == "pw [REDACTED:password]"

    def test_password_from_environment_registered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A password given through the environment is redacted."""
        monkeypatch.setenv("OPERATE_USER_PASSWORD", "fake-env-pass-01")
        OperateApp(home=tmp_path / ".operate")
        assert redact("pw fake-env-pass-01") == "pw [REDACTED:password]"

    def test_master_wallet_key_registered_when_loaded(self, tmp_path: Path) -> None:
        """The Pearl Signer key is redacted once the wallet loads it."""
        wallet, _ = EthereumMasterWallet.new(
            password="fake-pass-0002", path=tmp_path  # nosec B106
        )
        private_key = wallet.crypto.private_key
        digits = private_key[2:] if private_key.startswith("0x") else private_key
        assert redact(f"k {digits} 0x{digits}") == (
            f"k {PRIVATE_KEY_MARKER} {PRIVATE_KEY_MARKER}"
        )

    @pytest.mark.parametrize("decrypt", ["get_decrypted", "get_crypto_instance"])
    def test_stored_agent_key_registered_when_decrypted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decrypt: str
    ) -> None:
        """A stored agent key is redacted once it is decrypted."""
        keys_manager = KeysManager(
            path=tmp_path, logger=MagicMock(), password="fake-pass-0003"  # nosec B106
        )
        address = keys_manager.create()
        monkeypatch.setattr(redaction, "_REGISTRY", HeldValueRegistry())

        getattr(keys_manager, decrypt)(address)

        private_key = keys_manager.get_decrypted(address)["private_key"]
        assert redact(f"k {private_key}") == f"k {PRIVATE_KEY_MARKER}"


class TestFilterAndStreams:
    """The logging filter, stream wrappers and their installation."""

    def test_logged_exception_traceback_redacted(self) -> None:
        """A held value inside a logged exception is masked in the traceback text."""
        register_held_value("fake-held-0001", "password")
        out = io.StringIO()
        logger = _logger_writing_to(out, "test.redaction.exception")
        try:
            raise ValueError("bad fake-held-0001")
        except ValueError:
            logger.exception("failed")

        assert "fake-held-0001" not in out.getvalue()
        assert "ValueError: bad [REDACTED:password]" in out.getvalue()

    def test_stack_info_redacted(self) -> None:
        """A held value in a record's stack is masked."""
        register_held_value("fake-held-0002", "password")
        record = logging.LogRecord(
            "test",
            logging.INFO,
            __file__,
            1,
            "msg",
            None,
            None,
            sinfo="at fake-held-0002",
        )
        RedactingFilter().filter(record)
        assert record.stack_info == "at [REDACTED:password]"

    def test_unformattable_record(self) -> None:
        """A record whose message cannot be formatted is replaced, logger and level kept."""
        out = io.StringIO()
        logger = _logger_writing_to(out, "test.redaction.unparseable")
        logger.warning("%d items", "not-a-number")
        assert out.getvalue() == f"test.redaction.unparseable WARNING {UNPARSEABLE}\n"

    def test_unformattable_message_keeps_traceback(self) -> None:
        """A message that cannot be formatted does not discard the record's traceback."""
        out = io.StringIO()
        logger = _logger_writing_to(out, "test.redaction.unparseable_exc")
        try:
            raise KeyError("missing")
        except KeyError:
            logger.exception("%d failed", "not-a-number")
        assert out.getvalue().startswith(
            f"test.redaction.unparseable_exc ERROR {UNPARSEABLE}\nTraceback"
        )
        assert "KeyError: 'missing'" in out.getvalue()

    def test_unrenderable_traceback_replaced(self) -> None:
        """A traceback that cannot be rendered is replaced, and the message kept."""
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "failed", None, ("not", "an exc_info")  # type: ignore[arg-type]
        )
        RedactingFilter().filter(record)
        assert record.msg == "failed"
        assert record.exc_text == UNPARSEABLE
        assert record.exc_info is None

    def test_stream_wrapper_redacts_print_and_traceback(self) -> None:
        """print() output and an uncaught traceback are redacted line by line."""
        register_held_value("0x" + HELD_HEX, PRIVATE_KEY_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        print("key", HELD_HEX, file=stream)
        try:
            raise RuntimeError(f"boom {HELD_HEX}")
        except RuntimeError as e:
            traceback.print_exception(e, file=stream)
        stream.flush()

        assert HELD_HEX not in out.getvalue()
        assert f"key {PRIVATE_KEY_MARKER}\n" in out.getvalue()
        assert f"RuntimeError: boom {PRIVATE_KEY_MARKER}" in out.getvalue()

    def test_stream_wrapper_holds_partial_line(self) -> None:
        """A phrase split across writes is redacted whole."""
        out = io.StringIO()
        stream = RedactingStream(out)
        words = SEED_12.split()
        stream.write(" ".join(words[:6]) + " ")
        stream.write(" ".join(words[6:]) + "\n")
        assert out.getvalue() == f"{SEED_PHRASE_MARKER}\n"

    def test_stream_wrapper_flushes_partial_line_redacted(self) -> None:
        """flush() writes a pending partial line, redacted."""
        register_held_value("fake-held-0004", "password")
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("pw fake-held-0004")
        assert not out.getvalue()
        stream.flush()
        assert out.getvalue() == "pw [REDACTED:password]"

    def test_stream_wrapper_flush_after_wrapped_closed(self) -> None:
        """Flushing once the wrapped stream is closed writes nothing and does not raise."""
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("partial")
        out.close()
        stream.flush()

    def test_stream_wrapper_unredactable_text(self) -> None:
        """Text the redactor fails on is replaced by the unparseable marker."""
        out = io.StringIO()
        stream = RedactingStream(out)
        with patch("operate.redaction.redact", side_effect=RuntimeError("bad")):
            stream.write("anything\n")
        assert out.getvalue() == UNPARSEABLE

    def test_stream_wrapper_delegates_stream_properties(self) -> None:
        """Encoding, descriptor and terminal checks come from the wrapped stream."""
        wrapped = MagicMock()
        wrapped.encoding = "utf-8"
        wrapped.fileno.return_value = 2
        wrapped.isatty.return_value = True
        stream = RedactingStream(wrapped)
        assert stream.writable()
        assert stream.encoding == "utf-8"
        assert stream.fileno() == 2
        assert stream.isatty()

    def test_install_skips_missing_stream(
        self,
        isolated_output: t.Callable[[], t.Tuple[io.StringIO, io.StringIO]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A process with no stdout still gets its stderr wrapped."""
        isolated_output()
        monkeypatch.setattr(sys, "stdout", None)
        install_redaction()
        assert sys.stdout is None
        assert isinstance(sys.stderr, RedactingStream)

    def test_existing_root_handler_rewired(
        self, isolated_output: t.Callable[[], t.Tuple[io.StringIO, io.StringIO]]
    ) -> None:
        """A root handler created before installation writes through the wrapper."""
        _, stderr = isolated_output()
        handler = logging.StreamHandler(stderr)
        logging.getLogger().addHandler(handler)
        register_held_value("fake-held-0003", "password")

        install_redaction()
        logging.getLogger("test.redaction.rewired").warning("pw fake-held-0003")
        handler.flush()

        assert isinstance(handler.stream, RedactingStream)
        assert stderr.getvalue() == "pw [REDACTED:password]\n"

    def test_install_idempotent(
        self, isolated_output: t.Callable[[], t.Tuple[io.StringIO, io.StringIO]]
    ) -> None:
        """Installing twice wraps each stream and adds the filter once."""
        stdout, stderr = isolated_output()
        handler = logging.StreamHandler(stderr)
        logging.getLogger().addHandler(handler)

        install_redaction()
        install_redaction()

        assert isinstance(sys.stdout, RedactingStream)
        assert sys.stdout.wrapped is stdout
        assert isinstance(sys.stderr, RedactingStream)
        assert sys.stderr.wrapped is stderr
        assert handler.stream is sys.stderr
        assert sum(isinstance(f, RedactingFilter) for f in handler.filters) == 1

    def test_quickstart_installs_redaction(self) -> None:
        """Quickstart installs redaction before it does anything else."""
        calls: t.List[str] = []
        with (
            patch(
                "operate.cli.install_redaction",
                side_effect=lambda: calls.append("install"),
            ),
            patch(
                "operate.cli.OperateApp",
                side_effect=lambda: _record(calls, "app", MagicMock()),
            ),
            patch("operate.cli.run_service"),
        ):
            qs_start(  # type: ignore[call-arg]
                config="qs.json",
                attended="true",
                build_only=False,
                skip_dependency_check=False,
                use_binary=False,
            )

        assert calls[:2] == ["install", "app"]


class TestRequestSummary:
    """The request summary line."""

    KILL_PATH = "/fake-kill-route"

    @pytest.fixture
    def client(self) -> TestClient:
        """An app with the summary middleware and a few routes."""
        app = FastAPI()

        @app.post("/items/{item_id}")
        async def _post(item_id: str) -> dict:
            return {"id": item_id}

        @app.get("/items/{item_id}")
        async def _get(item_id: str) -> dict:
            if item_id == "missing":
                raise HTTPException(status_code=HTTPStatus.NOT_FOUND)
            if item_id == "broken":
                raise RuntimeError("broken")
            return {"id": item_id}

        @app.get("/bad-request")
        async def _bad_request() -> dict:
            raise HTTPException(status_code=HTTPStatus.BAD_REQUEST)

        @app.api_route("/items", methods=["HEAD", "OPTIONS"])
        async def _head() -> dict:
            return {}

        @app.get(self.KILL_PATH)
        async def _kill() -> dict:
            raise HTTPException(status_code=HTTPStatus.FORBIDDEN)

        app.add_middleware(
            RequestSummaryMiddleware,
            logger=logging.getLogger("test.request_log"),
            hidden_paths=(self.KILL_PATH,),
        )
        return TestClient(app, raise_server_exceptions=False)

    @staticmethod
    def _lines(caplog: pytest.LogCaptureFixture) -> t.List[str]:
        return [r.getMessage() for r in caplog.records if r.name == "test.request_log"]

    def test_request_line_post(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A successful POST logs one line with its route template."""
        with caplog.at_level(logging.INFO):
            client.post("/items/sc-1234", json={"body": "fake-body-0001"})
        (line,) = self._lines(caplog)
        assert line.startswith("POST /items/{item_id} 200 ")
        assert line.endswith("ms")
        assert "sc-1234" not in line
        assert "fake-body-0001" not in caplog.text

    def test_no_line_for_successful_get(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A successful read logs nothing."""
        with caplog.at_level(logging.INFO):
            client.get("/items/sc-1234")
        assert not self._lines(caplog)

    @pytest.mark.parametrize(("item_id", "status"), [("missing", 404), ("broken", 500)])
    def test_request_line_failed_read(
        self,
        client: TestClient,
        caplog: pytest.LogCaptureFixture,
        item_id: str,
        status: int,
    ) -> None:
        """A read that fails or raises logs one line."""
        with caplog.at_level(logging.INFO):
            client.get(f"/items/{item_id}")
        (line,) = self._lines(caplog)
        assert line.startswith(f"GET /items/{{item_id}} {status} ")

    def test_request_line_bad_request_read(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A read answered 400 is a failure and logs one line."""
        with caplog.at_level(logging.INFO):
            client.get("/bad-request")
        (line,) = self._lines(caplog)
        assert line.startswith("GET /bad-request 400 ")

    @pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
    def test_no_line_for_successful_head_or_options(
        self, client: TestClient, caplog: pytest.LogCaptureFixture, method: str
    ) -> None:
        """Successful HEAD and OPTIONS requests log nothing."""
        with caplog.at_level(logging.INFO):
            client.request(method, "/items")
        assert not self._lines(caplog)

    def test_request_raising_after_response_started_logged_as_500(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A request that raises after sending its status is logged as failed."""

        async def app(scope: t.Any, receive: t.Any, send: t.Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            raise RuntimeError("broken mid-response")

        middleware = RequestSummaryMiddleware(
            app, logger=logging.getLogger("test.request_log")
        )
        with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
            asyncio.run(
                middleware({"type": "http", "method": "GET"}, AsyncMock(), AsyncMock())
            )
        (line,) = self._lines(caplog)
        assert line.startswith(f"GET {UNMATCHED_ROUTE} 500 ")

    def test_daemon_app_hides_its_kill_route(
        self, client_no_account: TestClient
    ) -> None:
        """The daemon's summary middleware never logs its kill route."""
        app = client_no_account.app
        (summary,) = [
            m for m in app.user_middleware if m.cls is RequestSummaryMiddleware  # type: ignore[attr-defined]
        ]
        kill_routes = [
            r.path for r in app.routes if getattr(r, "name", "") == "_kill_server"  # type: ignore[attr-defined]
        ]
        assert kill_routes
        assert set(kill_routes) <= set(summary.kwargs["hidden_paths"])

    def test_kill_path_not_logged(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The kill route is never written, even when it fails."""
        with caplog.at_level(logging.INFO):
            client.get(self.KILL_PATH)
        assert not self._lines(caplog)

    def test_request_line_unmatched(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A request no route matches is logged as unmatched, not by its path."""
        with caplog.at_level(logging.INFO):
            client.get("/no/such/fake-path")
        (line,) = self._lines(caplog)
        assert line.startswith(f"GET {UNMATCHED_ROUTE} 404 ")
        assert "fake-path" not in line

    def test_lifespan_passed_through(self, caplog: pytest.LogCaptureFixture) -> None:
        """Non-HTTP scopes reach the app untouched and log nothing."""
        started: t.List[bool] = []

        @asynccontextmanager
        async def lifespan(_: FastAPI) -> t.AsyncIterator[None]:
            started.append(True)
            yield

        app = FastAPI(lifespan=lifespan)
        app.add_middleware(
            RequestSummaryMiddleware, logger=logging.getLogger("test.request_log")
        )
        with caplog.at_level(logging.INFO), TestClient(app):
            pass
        assert started
        assert not self._lines(caplog)

    def test_wallet_safe_body_not_logged(
        self,
        client_no_account: TestClient,
        password: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """POST /api/wallet/safe logs its summary line and none of its body."""
        client = client_no_account
        client.post("/api/account", json={"password": password})
        client.post("/api/wallet", json={"ledger_type": LedgerType.ETHEREUM})
        backup_owner = "0x" + "9" * 40
        with (
            caplog.at_level(logging.INFO),
            patch(
                "operate.wallet.master.EthereumMasterWallet.create_safe_and_transfer_excess",
                side_effect=RuntimeError("stop"),
            ),
        ):
            client.post(
                "/api/wallet/safe",
                json={"chain": "gnosis", "backup_owner": backup_owner},
            )

        assert backup_owner not in caplog.text
        assert "POST /api/wallet/safe 500 " in caplog.text
