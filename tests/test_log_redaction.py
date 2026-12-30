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

import io
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
import typing as t
import weakref
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from aea_ledger_ethereum.ethereum import EthereumCrypto

from operate import redaction
from operate.account.user import UserAccount
from operate.cli import OperateApp
from operate.data import DATA_DIR
from operate.keys import KeysManager
from operate.operate_http.launch import read_launch_config
from operate.redaction import (
    HeldValueRegistry,
    KEY_SECRET_KIND,
    PASSWORD_KIND,
    PRIVATE_KEY_KIND,
    RedactingFilter,
    RedactingStream,
    UNPARSEABLE,
    env_kind,
    install_redaction,
    redact,
    register_held_value,
    register_user_env_value,
)
from operate.services.service import Service
from operate.wallet.master import EthereumMasterWallet

# Fake values only: none of these is or was ever a real secret.

HELD_HEX = "0123456789abcdef" * 4
SEED_12 = "legal winner thank year wave sausage worth useful legal winner thank yellow"
BIP39_TWELVE_WORDS = "abandon ability able about above absent absorb abstract absurd abuse access accident".split()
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
VECTORS_PATH = DATA_DIR / "redaction_vectors.json"


@pytest.fixture(autouse=True)
def registry(fresh_redaction_registry: HeldValueRegistry) -> HeldValueRegistry:
    """An empty held-value registry for each test."""
    return fresh_redaction_registry


def _grows_linearly(
    build: t.Callable[[int], str],
    size: int,
    run: t.Callable[[str], object] = redact,
) -> bool:
    """``run``'s time grows with the input's size, not its square; best of three runs each, so any machine."""

    def best(text: str) -> float:
        times = []
        for _ in range(3):
            start = time.perf_counter()
            run(text)
            times.append(time.perf_counter() - start)
        return min(times)

    small = best(build(size))
    return best(build(8 * size)) < 20 * small


@pytest.fixture
def isolated_output(
    monkeypatch: pytest.MonkeyPatch,
) -> t.Iterator[t.Callable[[], t.Tuple[io.StringIO, io.StringIO]]]:
    """Called from the test body, since pytest's capture replaces the streams between setup and call."""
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


def _master_key_on_disk(wallet: EthereumMasterWallet, password: str) -> str:
    """Read the key from disk; ``wallet.crypto`` would register it."""
    return EthereumCrypto(
        private_key_path=str(wallet.key_path), password=password
    ).private_key


def _finishes_within(action: t.Callable[[], object]) -> None:
    """Run ``action`` on a thread; a Python-level hang (e.g. lock re-entry) fails the test, but a C call holding the GIL cannot be timed out."""
    errors: t.List[Exception] = []

    def run_action() -> None:
        try:
            action()
        except Exception as e:  # pylint: disable=broad-except
            errors.append(e)

    worker = threading.Thread(target=run_action, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "still running after 5 s"
    if errors:
        raise errors[0]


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
        ("text", "expected"),
        [
            (f"{SEED_12} zoo", SEED_PHRASE_MARKER),
            (f"seed phrase {SEED_12}", SEED_PHRASE_MARKER),
            (f"seed phrase {SEED_24}", SEED_PHRASE_MARKER),
            (
                f"words: {' '.join(SEED_24.split()[:13])}.",
                f"words: {SEED_PHRASE_MARKER}.",
            ),
        ],
    )
    def test_seed_phrase_longer_run_redacted(self, text: str, expected: str) -> None:
        """List words next to a mnemonic join its run, so the whole run is redacted."""
        assert redact(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            " ".join(SEED_12.split()[:11]),
            SEED_12.replace("sausage", "sausages"),
            SEED_12.replace("wave ", "wave, "),
            "The agent could not reach the RPC, retrying in five seconds",
        ],
    )
    def test_seed_phrase_near_misses_kept(self, text: str) -> None:
        """11 BIP-39 words, an off-list word, a run broken by punctuation, or ordinary text are kept."""
        assert redact(text) == text

    @pytest.mark.parametrize("phrase", [SEED_12.capitalize(), SEED_12.upper()])
    def test_seed_phrase_any_case_redacted(self, phrase: str) -> None:
        """A seed phrase written with capitals is redacted."""
        assert redact(f"restored {phrase}") == f"restored {SEED_PHRASE_MARKER}"

    @pytest.mark.parametrize(
        "text",
        [
            f"{' '.join(SEED_12.split()[:11])} fake-long-value-0001",
            f"{' '.join(SEED_12.split()[:11])} {JWT}",
            " ".join([TOKEN_MARKER] * 12),
            f"restored {SEED_12} with fake-long-value-0001",
            "password=hunter2'token': abc",
        ],
    )
    def test_redacting_twice_changes_nothing_more(self, text: str) -> None:
        """A log line is redacted by the filter and again by the stream, so a marker must not join a phrase."""
        register_held_value("fake-long-value-0001", "env:FAKE_LONG")
        once = redact(text)
        assert redact(once) == once

    @pytest.mark.parametrize(
        "text",
        [
            f"able-Xy9#pass {SEED_12}",
            f"{SEED_12} able-Xy9#pass",
            f"{' '.join(SEED_12.split()[:10])} ocean tiger 77",
        ],
    )
    def test_seed_phrase_takes_a_held_value_it_touches_whole(self, text: str) -> None:
        """A phrase run that takes a word of a held value takes all of it, so no part prints in clear."""
        register_held_value("able-Xy9#pass", PASSWORD_KIND)
        register_held_value("ocean tiger 77", "env:FAKE_EDGE")
        assert redact(text) == SEED_PHRASE_MARKER
        assert redact("x able-Xy9#pass y") == "x [REDACTED:password] y"

    def test_seed_phrase_ending_in_a_short_values_name_takes_the_value(self) -> None:
        """A short held value is redacted only after its name; a phrase that takes the name takes the value too."""
        register_held_value("abc", env_kind("ocean"))
        eleven = " ".join(SEED_12.split()[:11])
        assert redact(f"{eleven} ocean=abc") == SEED_PHRASE_MARKER

    def test_held_values_near_a_phrase_keep_their_own_markers(self) -> None:
        """Held values a phrase does not touch, overlapping ones included, keep their own markers."""
        register_held_value("fake-pass-0011", PASSWORD_KIND)
        register_held_value("pass-0011-tail", PASSWORD_KIND)
        register_held_value("true", "env:USE_X402")
        text = f"a fake-pass-0011-tail b USE_X402=no1 {SEED_12}"
        assert redact(text) == (
            f"a [REDACTED:password] b USE_X402=no1 {SEED_PHRASE_MARKER}"
        )

    def test_phrases_among_many_held_matches_stay_linear(self) -> None:
        """Growing phrases over many held matches stays linear."""
        register_held_value("q", PASSWORD_KIND)
        assert _grows_linearly(lambda n: f"{SEED_12} q, " * n, 2000)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                f"{SEED_12}0x{'ab' * 32}",
                f"{SEED_PHRASE_MARKER}{PRIVATE_KEY_MARKER}",
            ),
            (f"hunter2pw{SEED_12}", f"[REDACTED:password]{SEED_PHRASE_MARKER}"),
        ],
    )
    def test_seed_phrase_glued_to_a_held_value_redacted_in_one_pass(
        self, text: str, expected: str
    ) -> None:
        """A held value glued to a phrase's edge word hides it until its marker goes in, so phrases run again."""
        register_held_value(f"0x{'ab' * 32}", PRIVATE_KEY_KIND)
        register_held_value("hunter2pw", PASSWORD_KIND)
        assert redact(text) == expected
        assert redact(expected) == expected

    def test_held_spans_computed_only_for_a_line_with_a_phrase(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Lines with no phrase skip the held-span scan."""
        spans = MagicMock(return_value=[])
        monkeypatch.setattr(redaction._REGISTRY, "spans", spans)
        redact("no phrase here")
        spans.assert_not_called()
        redact(SEED_12)
        spans.assert_called_once()

    def test_phrases_over_a_long_line_stay_linear(self) -> None:
        """Building the output once per line, not once per phrase, keeps a long line linear."""
        assert _grows_linearly(lambda n: f"{SEED_12}, " * n, 6000)

    def test_spans_map_short_values_back_to_the_original_text(
        self, registry: HeldValueRegistry
    ) -> None:
        """A short value found after the plain values are replaced is mapped back to where it is in the original."""
        registry.register("hunter2pw", PASSWORD_KIND)
        registry.register("abc", env_kind("FOO"))
        assert registry.spans("FOO=abchunter2pw x") == [(0, 7), (7, 16)]
        assert registry.spans("hunter2pw x FOO=abc") == [(0, 9), (12, 19)]
        assert registry.spans("x FOO=abc") == [(2, 9)]

    def test_held_value_running_past_a_marker_end_redacted(self) -> None:
        """Only a match wholly inside a marker is skipped; one that runs past its end is redacted."""
        register_held_value("password] tail-0001", PASSWORD_KIND)
        assert (
            redact("[REDACTED:password] tail-0001") == "[REDACTED:[REDACTED:password]"
        )

    def test_two_phrases_joined_by_a_held_value_become_one_marker(self) -> None:
        """A held value that both runs touch joins them into one redacted span."""
        register_held_value("yellow-able", PASSWORD_KIND)
        words = SEED_12.split()[:11]
        text = f"{' '.join(words)} yellow-able {' '.join(words)}"
        assert redact(text) == SEED_PHRASE_MARKER

    def test_bare_integer_kept_only_under_a_token_name(self) -> None:
        """A bare integer under a token name is an id; under other secret names it is redacted, as is a held short value after its own name."""
        register_held_value("7", "env:MAX_BETS")
        assert redact("chain_data.token=42") == "chain_data.token=42"
        assert redact("token_id=7") == "token_id=7"
        assert redact("password=12345678") == f"password={TOKEN_MARKER}"
        assert redact('{"secret": 987654}') == f'{{"secret": {TOKEN_MARKER}}}'
        assert redact('{"token": "42"}') == f'{{"token": "{TOKEN_MARKER}"}}'
        assert redact("MAX_BETS=7") == "MAX_BETS=[REDACTED:env:MAX_BETS]"

    @pytest.mark.parametrize(
        "text",
        [
            "token" * 20000,
            "password" * 20000,
            "eyJ-" * 50000,
            "eyJ_" * 50000,
            "eyJa" * 50000,
        ],
        ids=["token", "password", "eyJ-", "eyJ_", "eyJa"],
    )
    def test_long_run_of_name_characters_is_fast(self, text: str) -> None:
        """Redaction stays linear on a long run of name or token characters."""
        start = time.monotonic()
        assert redact(text) == text
        # Linear takes milliseconds; the quadratic form takes tens of seconds.
        assert time.monotonic() - start < 5

    def test_held_agent_key_any_form(self, tmp_path: Path) -> None:
        """An agent key the middleware creates is redacted with or without 0x, in any case."""
        keys_manager = KeysManager(path=tmp_path, logger=MagicMock(), password=None)
        address = keys_manager.create()
        private_key = keys_manager.get(address).private_key
        digits = private_key.removeprefix("0x")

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

    def test_held_value_redacted_as_python_repr_writes_it(self) -> None:
        """A held value with both quote kinds is found as repr() writes it, in a dict or alone."""
        value = "fake'both\"pw-0001"
        register_held_value(value, PASSWORD_KIND)
        assert redact(f"pw {value!r}") == "pw '[REDACTED:password]'"
        assert redact(str({"p": value})) == "{'p': '[REDACTED:password]'}"

    def test_line_that_is_only_a_tx_hash_kept(self) -> None:
        """A line holding only an unlabelled 64-hex value is kept, like any unlabelled one."""
        for text in (TX_HASH, f"  {TX_HASH[2:]}\n"):
            assert redact(text) == text

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                f"{HELD_HEX}fake8888",
                f"{PRIVATE_KEY_MARKER}[REDACTED:env:FAKE_EIGHT]",
            ),
            (f"ab{HELD_HEX}", f"ab{PRIVATE_KEY_MARKER}"),
            (f"fake8888{HELD_HEX}", f"[REDACTED:env:FAKE_EIGHT]{PRIVATE_KEY_MARKER}"),
            (
                f"key={'1f' * 32}{' '.join(['zoo'] * 12)}",
                f"key={PRIVATE_KEY_MARKER}{SEED_PHRASE_MARKER}",
            ),
            (f"key={'1f' * 32}" * 5, f"key={PRIVATE_KEY_MARKER}" * 5),
            (
                f"key={'1f' * 32}private_key={'1f' * 32}",
                f"key={PRIVATE_KEY_MARKER}private_key={PRIVATE_KEY_MARKER}",
            ),
        ],
    )
    def test_secret_glued_to_another_redacted_in_one_pass(
        self, text: str, expected: str
    ) -> None:
        """A secret glued to a held or labelled key is redacted by one pass of the rules, without repeating them."""
        register_held_value(HELD_HEX, PRIVATE_KEY_KIND)
        register_held_value("fake8888", "env:FAKE_EIGHT")
        assert (
            redaction._redact_once(text) == expected
        )  # pylint: disable=protected-access

    def test_env_value_of_40_hex_without_0x_held(self) -> None:
        """Only a 0x-prefixed env value is taken for an address; 40 bare hex digits are held."""
        register_held_value("9a" * 20, "env:FAKE_HEX")
        assert redact(f"v {'9a' * 20}") == "v [REDACTED:env:FAKE_HEX]"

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
            ('{"password":"abc\\"defgh"}', f'{{"password":"{TOKEN_MARKER}"}}'),
            ('password="abc\\"', f'password="{TOKEN_MARKER}"'),
            ("{'password': \"pa'ss123\"}", f"{{'password': \"{TOKEN_MARKER}\"}}"),
            ("{'api_key': 'ab\"cd1234'}", f"{{'api_key': '{TOKEN_MARKER}'}}"),
            (
                "password=\"abc', \"api_key\": 'sk-live-123'",
                f'password="{TOKEN_MARKER}"api_key": \'{TOKEN_MARKER}\'',
            ),
            (
                'password="abc\\", token="secretvalue123"',
                f'password="{TOKEN_MARKER}"{TOKEN_MARKER}"',
            ),
        ],
    )
    def test_token_shapes_redacted(self, text: str, expected: str) -> None:
        """Bearer tokens, JWTs and values under secret names are redacted."""
        assert redact(text) == expected

    @pytest.mark.parametrize("value", ["", None, 42])
    def test_empty_or_non_text_value_not_held(self, value: t.Any) -> None:
        """Registering an empty or non-text value holds nothing and does not raise."""
        register_held_value(value, PASSWORD_KIND)
        assert redact(f"x {value} 4242") == f"x {value} 4242"

    def test_held_values_redacted_as_written_in_json(self) -> None:
        """A held value with a quote or backslash is also found JSON-escaped, short ones after their name too."""
        register_held_value('fake"quote\\pw', PASSWORD_KIND)
        register_held_value('a"b', env_kind("QUOTED"))
        text = '{"v": "fake\\"quote\\\\pw", "QUOTED": "a\\"b"}'
        assert redact(text) == (
            '{"v": "[REDACTED:password]", "QUOTED": "[REDACTED:env:QUOTED]"}'
        )

    def test_value_holding_a_held_value_redacted_whole(self) -> None:
        """A secret value that only starts with a marker is not already redacted."""
        register_held_value("fake-pass-0001", PASSWORD_KIND)
        assert redact('password="fake-pass-0001-tail"') == f'password="{TOKEN_MARKER}"'

    def test_short_env_value_with_no_name_not_held(self) -> None:
        """An env kind with no name gives a short value no name to follow, so it is not held."""
        register_held_value("true", env_kind(""))
        text = '{"flag": true}, use : true'
        assert redact(text) == text

    def test_longer_held_value_wins_over_one_it_contains(self) -> None:
        """A held value inside a longer one does not split the longer one."""
        register_held_value("fake-pass-0001", PASSWORD_KIND)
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

    def test_held_word_inside_seed_phrase(self) -> None:
        """A held env value that is a word of the phrase does not split it."""
        register_held_value("umbrella", "env:FAKE_WORD")
        phrase = SEED_12.replace("wave", "umbrella")
        assert redact(f"restored {phrase}") == f"restored {SEED_PHRASE_MARKER}"

    def test_short_env_value_only_after_name(self) -> None:
        """A short user env value is redacted only after its own name."""
        register_held_value("true", "env:USE_X402")
        assert redact("USE_X402=false") == "USE_X402=false"
        assert redact('USE_X402=true, {"USE_X402": "true"}, healthy: true') == (
            "USE_X402=[REDACTED:env:USE_X402], "
            '{"USE_X402": "[REDACTED:env:USE_X402]"}, healthy: true'
        )

    def test_redaction_vectors(self) -> None:
        """Every shipped vector turns its input into its expected output, which a second pass leaves alone."""
        vectors = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
        for held in vectors["held"]:
            register_held_value(held["value"], held["kind"])

        failures = [
            case["name"]
            for case in vectors["cases"]
            if redact(case["input"]) != case["expected"]
            or redact(case["expected"]) != case["expected"]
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

    def test_master_wallet_key_registered_when_loaded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Pearl Signer key is redacted once the wallet loads it."""
        wallet, _ = EthereumMasterWallet.new(
            password="fake-pass-0002", path=tmp_path  # nosec B106
        )
        private_key = _master_key_on_disk(wallet, "fake-pass-0002")  # nosec B106
        digits = private_key.removeprefix("0x")
        monkeypatch.setattr(redaction, "_REGISTRY", HeldValueRegistry())
        assert redact(f"k {digits}") == f"k {digits}"

        assert wallet.crypto.private_key == private_key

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
        private_key = EthereumCrypto.decrypt(
            keys_manager.get(address).private_key,
            password="fake-pass-0003",  # nosec B106
        )
        monkeypatch.setattr(redaction, "_REGISTRY", HeldValueRegistry())
        assert redact(f"k {private_key}") == f"k {private_key}"

        getattr(keys_manager, decrypt)(address)

        assert redact(f"k {private_key}") == f"k {PRIVATE_KEY_MARKER}"

    @pytest.mark.parametrize("change", ["new", "update", "force_update"])
    def test_changed_password_registered(self, tmp_path: Path, change: str) -> None:
        """A password the account is created or changed with is redacted."""
        new_password = "fake-new-pass-01"  # nosec B105
        path = tmp_path / "user.json"
        if change == "new":
            UserAccount.new(password=new_password, path=path)
        else:
            account = UserAccount.new(
                password="fake-old-pass-01", path=path
            )  # nosec B106
            if change == "update":
                account.update("fake-old-pass-01", new_password)
            else:
                account.force_update(new_password)
        assert redact(f"pw {new_password}") == "pw [REDACTED:password]"

    @pytest.mark.parametrize("source", ["new", "import_from_mnemonic"])
    def test_master_wallet_key_registered_when_created(
        self, tmp_path: Path, source: str
    ) -> None:
        """The Pearl Signer key is redacted as soon as it is created or derived."""
        if source == "new":
            wallet, _ = EthereumMasterWallet.new(
                password="fake-pass-0004", path=tmp_path  # nosec B106
            )
        else:
            wallet, _ = EthereumMasterWallet.import_from_mnemonic(
                mnemonic=SEED_12, password="fake-pass-0004", path=tmp_path  # nosec B106
            )
        private_key = _master_key_on_disk(wallet, "fake-pass-0004")  # nosec B106
        assert redact(f"k {private_key}") == f"k {PRIVATE_KEY_MARKER}"

    def test_master_wallet_key_registered_on_mnemonic_password_reset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Pearl Signer key derived to reset the password is redacted."""
        wallet, mnemonic = EthereumMasterWallet.new(
            password="fake-pass-0005", path=tmp_path  # nosec B106
        )
        private_key = _master_key_on_disk(wallet, "fake-pass-0005")  # nosec B106
        monkeypatch.setattr(redaction, "_REGISTRY", HeldValueRegistry())

        wallet.update_password_with_mnemonic(" ".join(mnemonic), "fake-pass-0006")

        assert redact(f"k {private_key}") == f"k {PRIVATE_KEY_MARKER}"


class TestFilterAndStreams:
    """The logging filter, stream wrappers and their installation."""

    def test_logged_exception_traceback_redacted(self) -> None:
        """A held value inside a logged exception is masked in the traceback text."""
        register_held_value("fake-held-0001", PASSWORD_KIND)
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
        register_held_value("fake-held-0002", PASSWORD_KIND)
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
        """A record whose message cannot be formatted is replaced, logger and level kept, and its call site named."""
        out = io.StringIO()
        logger = _logger_writing_to(out, "test.redaction.unparseable")
        logger.warning("%d items", "not-a-number")
        assert re.fullmatch(
            rf"test\.redaction\.unparseable WARNING {re.escape(UNPARSEABLE)} "
            r"\(TypeError at test_log_redaction\.py:\d+\)\n",
            out.getvalue(),
        )
        assert "not-a-number" not in out.getvalue()

    def test_unformattable_record_leaves_the_failure_notice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A caller's format error is not reported, so a later redactor failure still is."""
        record = logging.LogRecord(
            "test", logging.WARNING, __file__, 1, "%d items", ("x",), None
        )
        raw_stderr = io.StringIO()
        with patch.object(sys, "__stderr__", raw_stderr):
            RedactingFilter().filter(record)
            assert raw_stderr.getvalue() == ""

            monkeypatch.setattr(
                redaction, "redact", MagicMock(side_effect=RuntimeError("broken"))
            )
            RedactingFilter().filter(
                logging.LogRecord("test", logging.INFO, __file__, 1, "ok", None, None)
            )
        assert record.msg == f"{UNPARSEABLE} (TypeError at test_log_redaction.py:1)"
        assert raw_stderr.getvalue().startswith(
            "Output redaction failed (RuntimeError at "
        )

    def test_unformattable_message_keeps_traceback(self) -> None:
        """A message that cannot be formatted does not discard the record's traceback."""
        out = io.StringIO()
        logger = _logger_writing_to(out, "test.redaction.unparseable_exc")
        try:
            raise KeyError("missing")
        except KeyError:
            logger.exception("%d failed", "not-a-number")
        assert out.getvalue().startswith(
            f"test.redaction.unparseable_exc ERROR {UNPARSEABLE} (TypeError at "
        )
        assert ")\nTraceback" in out.getvalue()
        assert "KeyError: 'missing'" in out.getvalue()

    def test_unrenderable_traceback_replaced(self) -> None:
        """A traceback that cannot be rendered is replaced, and the message kept."""
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "failed", None, ("not", "an exc_info")  # type: ignore[arg-type]
        )
        raw_stderr = io.StringIO()
        with patch.object(sys, "__stderr__", raw_stderr):
            RedactingFilter().filter(record)
        assert record.msg == "failed"
        assert record.exc_text == UNPARSEABLE
        assert record.exc_info is None
        assert raw_stderr.getvalue().startswith("Output redaction failed (")

    def test_stream_wrapper_keeps_reentered_partial_line(self) -> None:
        """A handler's unfinished line is kept, after the outer call's own partial line, and written once."""
        out = io.StringIO()
        stream = RedactingStream(out)

        def handler_writes_partial(text: str) -> str:
            if text == "outer\n":
                stream.write("tail")
            return text

        with patch("operate.redaction.redact", side_effect=handler_writes_partial):
            _finishes_within(lambda: stream.write("outer\nab"))
        stream.write("\n")
        stream.flush()
        assert out.getvalue() == "outer\nabtail\n"

    def test_stream_wrapper_flush_keeps_line_when_write_fails(self) -> None:
        """A flush whose write fails keeps the partial line for the next flush."""

        class FailsOnce(io.StringIO):
            failed = False

            def write(self, text: str) -> int:
                if not self.failed:
                    self.failed = True
                    raise OSError("pipe closed")
                return super().write(text)

        out = FailsOnce()
        stream = RedactingStream(out)
        stream.write("partial")
        with pytest.raises(OSError, match="pipe closed"):
            stream.flush()
        stream.flush()
        assert out.getvalue() == "partial"

    def test_stream_wrapper_reentry_during_flush(self) -> None:
        """A handler writing while flush() writes the partial line neither repeats nor drops text."""
        out = io.StringIO()
        stream = RedactingStream(out)

        def handler_writes_during_flush(text: str) -> str:
            if text == "partial":
                stream.write("msg\n")
                stream.write("x")
            return text

        stream.write("partial")
        with patch("operate.redaction.redact", side_effect=handler_writes_during_flush):
            _finishes_within(stream.flush)
        stream.flush()
        assert out.getvalue() == "msg\npartialx"

    def test_failure_notice_without_console(self) -> None:
        """With no raw stderr at all, a failed line still becomes the marker."""
        out = io.StringIO()
        stream = RedactingStream(out)
        with (
            patch("operate.redaction.redact", side_effect=RuntimeError("bad")),
            patch.object(sys, "__stderr__", None),
        ):
            stream.write("line\n")
        assert out.getvalue() == f"{UNPARSEABLE}\n"

    def test_failure_notice_on_closed_stderr(self) -> None:
        """A raw stderr that is gone does not turn a failed line into a raised error."""
        out = io.StringIO()
        logger = _logger_writing_to(out, "test.redaction.closed")
        closed = io.StringIO()
        closed.close()
        with (
            patch("operate.redaction.redact", side_effect=RuntimeError("bad")),
            patch.object(sys, "__stderr__", closed),
        ):
            logger.warning("anything")
        assert out.getvalue() == f"test.redaction.closed WARNING {UNPARSEABLE}\n"

    def test_stream_wrapper_reentry_mid_buffer_writes_each_line_once(self) -> None:
        """A handler writing while the outer write updates the buffer neither repeats nor drops lines."""
        out = io.StringIO()
        stream = RedactingStream(out)

        class ReentersOnAppend(str):
            """Writes from a "signal handler" as the buffer is extended."""

            def __radd__(self, other: str) -> str:
                # As print() would: label and value in separate writes.
                stream.write("Authorization: Bearer ")
                stream.write("fake-bearer-0009")
                stream.write("\n")
                stream.flush()
                return str.__add__(other, str(self))

        stream.write("a\nb")
        _finishes_within(lambda: stream.write(ReentersOnAppend("x\n")))
        stream.flush()
        assert sorted(out.getvalue().splitlines()) == [
            "Authorization: Bearer [REDACTED:token]",
            "a",
            "bx",
        ]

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
        register_held_value("fake-held-0004", PASSWORD_KIND)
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
        raw_stderr = io.StringIO()
        with (
            patch("operate.redaction.redact", side_effect=RuntimeError("bad text")),
            patch.object(sys, "__stderr__", raw_stderr),
        ):
            stream.write("first secret\n")
            stream.write("second secret\n")
        assert out.getvalue() == f"{UNPARSEABLE}\n{UNPARSEABLE}\n"
        notice = raw_stderr.getvalue()
        assert notice.startswith("Output redaction failed (RuntimeError at ")
        assert notice.endswith(f"); affected output is written as {UNPARSEABLE}\n")
        assert notice.count("\n") == 1
        assert "secret" not in notice

    def test_failure_reported_once_per_type_and_innermost_line(self) -> None:
        """A failure is reported once per (type, innermost file and line): the line that raised, not the caller's."""
        raw_stderr = io.StringIO()
        # pylint: disable-next=protected-access
        report_failure = redaction._report_redaction_failure

        def raise_here(kind: t.Type[Exception]) -> None:
            raise kind("bad text")

        def raise_elsewhere() -> None:
            raise RuntimeError("bad text")

        def report(failing: t.Callable[[], None]) -> None:
            try:
                failing()
            except Exception as e:  # pylint: disable=broad-except
                report_failure(e)

        here = raise_here.__code__.co_firstlineno + 1
        elsewhere = raise_elsewhere.__code__.co_firstlineno + 1
        with patch.object(sys, "__stderr__", raw_stderr):
            report(lambda: raise_here(RuntimeError))
            report(lambda: raise_here(RuntimeError))
            report(lambda: raise_here(ValueError))
            report(raise_elsewhere)
        assert [line.split(")")[0] for line in raw_stderr.getvalue().splitlines()] == [
            f"Output redaction failed (RuntimeError at test_log_redaction.py:{here}",
            f"Output redaction failed (ValueError at test_log_redaction.py:{here}",
            f"Output redaction failed (RuntimeError at test_log_redaction.py:{elsewhere}",
        ]

    def test_failure_place_read_without_the_source_file(self) -> None:
        """The notice names the failing line without reading the source file."""
        raw_stderr = io.StringIO()
        with (
            patch.object(sys, "__stderr__", raw_stderr),
            patch("linecache.getline", side_effect=AssertionError) as getline,
        ):
            try:
                raise RuntimeError("bad text")
            except RuntimeError as e:
                redaction._report_redaction_failure(  # pylint: disable=protected-access
                    e
                )
        getline.assert_not_called()
        assert raw_stderr.getvalue().startswith(
            "Output redaction failed (RuntimeError at test_log_redaction.py:"
        )

    def test_failure_notice_retried_after_a_failed_write(self) -> None:
        """A notice whose write fails is written by the next failure from the same place."""
        raw_stderr = MagicMock()
        raw_stderr.write.side_effect = [BlockingIOError, None]
        error = RuntimeError("bad text")
        # pylint: disable-next=protected-access
        report_failure = redaction._report_redaction_failure
        with patch.object(sys, "__stderr__", raw_stderr):
            report_failure(error)
            report_failure(error)
        assert raw_stderr.write.call_count == 2

    def test_failure_with_no_traceback_reported_at_an_unknown_place(self) -> None:
        """An exception that was never raised has no frame to name."""
        raw_stderr = io.StringIO()
        with patch.object(sys, "__stderr__", raw_stderr):
            redaction._report_redaction_failure(  # pylint: disable=protected-access
                RuntimeError("bad text")
            )
        assert raw_stderr.getvalue().startswith(
            "Output redaction failed (RuntimeError at <unknown>:0)"
        )

    def test_failure_notice_that_cannot_be_built_is_dropped(self) -> None:
        """A failure while building the notice is swallowed, so the caller still writes the marker."""
        raw_stderr = io.StringIO()
        with (
            patch.object(sys, "__stderr__", raw_stderr),
            patch("operate.redaction._innermost_location", side_effect=MemoryError),
        ):
            redaction._report_redaction_failure(  # pylint: disable=protected-access
                RuntimeError("bad text")
            )
        assert raw_stderr.getvalue() == ""

    def test_stream_wrapper_reentrant_write(self) -> None:
        """A write from a signal handler while the stream is mid-write does not block."""
        out = io.StringIO()
        stream = RedactingStream(out)

        def handler_logs_during_redaction(text: str) -> str:
            if text == "outer\n":
                stream.write("from handler\n")
            return text

        with patch(
            "operate.redaction.redact", side_effect=handler_logs_during_redaction
        ):
            _finishes_within(lambda: stream.write("outer\n"))
        assert sorted(out.getvalue().splitlines()) == ["from handler", "outer"]

    def test_registry_reentrant_redact(self, registry: HeldValueRegistry) -> None:
        """Redacting while the same thread holds the registry lock does not block."""
        registry.register("fake-held-0007", PASSWORD_KIND)

        def redact_inside_register() -> None:
            with registry._lock:  # pylint: disable=protected-access
                assert registry.redact("fake-held-0007") == "[REDACTED:password]"

        _finishes_within(redact_inside_register)

    def test_stream_wrapper_unredactable_partial_line(self) -> None:
        """A flushed partial line the redactor fails on gets no line break added."""
        out = io.StringIO()
        stream = RedactingStream(out)
        with (
            patch("operate.redaction.redact", side_effect=RuntimeError("bad")),
            patch.object(sys, "__stderr__", io.StringIO()),
        ):
            stream.write("partial")
            stream.flush()
        assert out.getvalue() == UNPARSEABLE

    def test_filter_failure_reported(self) -> None:
        """A record the redactor fails on is written as the unparseable marker and reported on the raw stderr."""
        raw_stderr = io.StringIO()
        out = io.StringIO()
        logger = _logger_writing_to(out, "test.redaction.report")
        with (
            patch("operate.redaction.redact", side_effect=RuntimeError("bad text")),
            patch.object(sys, "__stderr__", raw_stderr),
        ):
            logger.warning("anything")
        assert out.getvalue() == f"test.redaction.report WARNING {UNPARSEABLE}\n"
        assert raw_stderr.getvalue().startswith(
            "Output redaction failed (RuntimeError at "
        )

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
        register_held_value("fake-held-0003", PASSWORD_KIND)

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

    def test_non_stream_root_handler_filtered_once(
        self, isolated_output: t.Callable[[], t.Tuple[io.StringIO, io.StringIO]]
    ) -> None:
        """A root handler on another stream is filtered once and left on its stream."""
        isolated_output()
        own_stream = io.StringIO()
        handler = logging.StreamHandler(own_stream)
        logging.getLogger().addHandler(handler)
        register_held_value("fake-held-0005", PASSWORD_KIND)

        install_redaction()
        install_redaction()
        logging.getLogger("test.redaction.own").warning("pw fake-held-0005")

        assert handler.stream is own_stream
        assert sum(isinstance(f, RedactingFilter) for f in handler.filters) == 1
        assert own_stream.getvalue() == "pw [REDACTED:password]\n"

    def test_held_value_in_format_args_redacted(self) -> None:
        """A held value passed as a %-style argument is redacted."""
        register_held_value("fake-held-0006", PASSWORD_KIND)
        out = io.StringIO()
        logger = _logger_writing_to(out, "test.redaction.args")
        logger.warning("pw %s", "fake-held-0006")
        assert out.getvalue() == "test.redaction.args WARNING pw [REDACTED:password]\n"


LONG_HELD = "fake-held-0010-longpw"
LONG_HELD_MARKER = "[REDACTED:password]"
FORK_DEADLINE_SECONDS = 10
WRITER_THREADS = 8
LINES_PER_WRITER = 40


def _hold_locks(*locks: t.Any) -> t.Tuple[threading.Event, threading.Thread]:
    """Acquire ``locks`` on another thread and keep them until the returned event is set."""
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        for lock in locks:
            lock.acquire()
        held.set()
        release.wait()
        for lock in reversed(locks):
            lock.release()

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(5)
    return release, holder


def _exit_status_within(pid: int, seconds: float) -> t.Optional[int]:
    """The exit status of child ``pid``, or None (after killing it) if it is still running after ``seconds``."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.05)
    os.kill(pid, 9)
    os.waitpid(pid, 0)
    return None


class TestStreamFlushAndThreads:
    """Partial-line flushes, process exit, forked children and concurrent writers."""

    def test_flush_keeps_back_a_held_value_the_line_may_still_complete(self) -> None:
        """A flush mid-value writes only the text before it; the finished line is redacted whole."""
        register_held_value(LONG_HELD, PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("pw fake-held-0010-")
        stream.flush()
        assert out.getvalue() == "pw "
        stream.write("longpw\n")
        assert out.getvalue() == f"pw {LONG_HELD_MARKER}\n"

    @pytest.mark.parametrize("partial", ["Enter the chain: ", "Downloading 50%"])
    def test_flush_writes_a_partial_line_nothing_could_complete(
        self, partial: str
    ) -> None:
        """A partial line no held value or rule could still match at its end is written whole on flush."""
        register_held_value(LONG_HELD, PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write(partial)
        stream.flush()
        assert out.getvalue() == partial

    @pytest.mark.parametrize(
        ("offset", "kept_back"),
        [
            (redaction._RULE_TAIL_REACH - 20, True),
            (redaction._RULE_TAIL_REACH + 20, False),
        ],  # pylint: disable=protected-access
    )
    def test_flush_looks_for_a_secret_name_within_its_reach(
        self, offset: int, kept_back: bool
    ) -> None:
        """A secret name whose quoted value runs to the flush is kept back if it starts within the reach, the stated limit."""
        partial = 'x password: "' + "v" * (offset - len('password: "'))
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write(partial)
        stream.flush()
        assert out.getvalue() == ("x " if kept_back else partial)

    def test_flush_keeps_back_words_before_a_short_values_name(self) -> None:
        """The words before a short held value's name may join a phrase with what follows, so they wait too."""
        register_held_value("xyz", env_kind("ABOUT"))
        register_held_value("fake-long-value-0001", env_kind("FAKE_LONG"))
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("abandon " * 11 + "ABOUT=")
        stream.flush()
        assert not out.getvalue()
        stream.write("xyzfake-long-value-0001\n")
        assert out.getvalue() == f"{SEED_PHRASE_MARKER}[REDACTED:env:FAKE_LONG]\n"

    def test_flush_cut_moved_back_by_words_stays_out_of_a_held_value(self) -> None:
        """A cut moved back over words that may join a phrase is moved out of the held value it lands in."""
        register_held_value("fake-held-0010 aban", PASSWORD_KIND)
        register_held_value("xyz", env_kind("ABOUT"))
        line = "fake-held-0010 abandon ability able ABOUT=xyz\n"
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write(line[:-4])
        stream.flush()
        assert not out.getvalue()
        stream.write(line[-4:])
        assert out.getvalue() == redact(line)

    def test_flush_keeps_back_words_glued_to_a_key_after_a_held_value(self) -> None:
        """Words glued to a labelled key, after a held value of another length than its marker, wait for their phrase."""
        register_held_value("fake-held-0099", PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("fake-held-0099 key=" + "7c" * 32 + "zoo zoo zoo ")
        stream.flush()
        assert out.getvalue() == f"[REDACTED:password] key={PRIVATE_KEY_MARKER}"
        stream.write(" ".join(["zoo"] * 9) + "\n")
        assert out.getvalue() == (
            f"[REDACTED:password] key={PRIVATE_KEY_MARKER}{SEED_PHRASE_MARKER}\n"
        )

    def test_flush_keeps_back_only_the_last_word_after_a_quote(self) -> None:
        """Words split by quotes cannot join one phrase, so only the last word and its quote wait."""
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("x" + "'abandon" * 3)
        stream.flush()
        assert out.getvalue() == "x'abandon'abandon"

    def test_flush_writes_a_whole_phrase_before_a_held_value(self) -> None:
        """Twelve words before the cut are a phrase on their own, so they are written as one."""
        register_held_value(LONG_HELD, PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write(SEED_12 + " fake-held-0010-")
        stream.flush()
        assert out.getvalue() == f"{SEED_PHRASE_MARKER} "

    @pytest.mark.parametrize("size", [1, 10, 100])
    def test_flush_keeps_back_a_chain_of_overlapping_held_and_label_spans(
        self, size: int
    ) -> None:
        """One overlap left unmerged would put the cut inside a held value, and moving out of each in turn would take quadratic time."""
        register_held_value("vvvv,qq", PASSWORD_KIND)
        cut = redaction._unfinished_start  # pylint: disable=protected-access
        assert cut("token=" + "vvvv,qqtoken=" * size + "vvv") == 0
        assert _grows_linearly(
            lambda n: "token=" + "vvvv,qqtoken=" * n + "vvv", 100, run=cut
        )

    def test_flush_keeps_back_a_label_glued_to_a_held_value(self) -> None:
        """A label right after a held value is found as the redactor finds it, once that value is a marker."""
        register_held_value("fake-held-0099", redaction.TOKEN_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("fake-held-0099private_key=0x")
        stream.flush()
        assert out.getvalue() == TOKEN_MARKER
        stream.write("1f" * 32 + "\n")
        assert out.getvalue() == f"{TOKEN_MARKER}private_key={PRIVATE_KEY_MARKER}\n"

    def test_flush_keeps_back_a_key_labelled_only_after_a_held_value(self) -> None:
        """A key whose label follows a held value, and which ends like a held key starts, is not split."""
        register_held_value("fake-held-0099", PASSWORD_KIND)
        register_held_value("1f" + "2e" * 31, PRIVATE_KEY_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("fake-held-0099private_key=0x" + "cd" * 31 + "1f")
        stream.flush()
        assert out.getvalue() == "[REDACTED:password]"
        stream.write("\n")
        assert (
            out.getvalue() == f"[REDACTED:password]private_key={PRIVATE_KEY_MARKER}\n"
        )

    def test_flush_does_not_split_a_held_value_overlapping_a_label(self) -> None:
        """A held value that overlaps the start of a labelled key is kept back with it, not cut in two."""
        register_held_value("ab-x private", PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("ab-x private_key=0x" + "1f" * 32 + "pass")
        stream.flush()
        assert not out.getvalue()

    def test_flush_keeps_back_a_phrase_that_starts_with_a_held_value(self) -> None:
        """BIP-39 words after a held value are found in the text as written, so the phrase stays whole."""
        register_held_value("abandon ability", PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("x " + " ".join(BIP39_TWELVE_WORDS))
        stream.flush()
        assert out.getvalue() == "x "
        stream.write(" account\n")
        assert out.getvalue() == f"x {SEED_PHRASE_MARKER}\n"

    def test_flush_keeps_back_only_the_end_of_a_long_run_of_words(self) -> None:
        """A run of BIP-39 words longer than any phrase is written but for its end, as a phrase, so held text stays bounded."""
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("got " + " ".join(["zoo"] * 40))
        stream.flush()
        assert out.getvalue() == f"got {SEED_PHRASE_MARKER} "
        stream.write(" zoo\n")
        assert out.getvalue() == f"got {SEED_PHRASE_MARKER} {SEED_PHRASE_MARKER}\n"

    @pytest.mark.parametrize(
        ("first", "rest", "written", "expected"),
        [
            (
                "private_key=",
                "1f" * 32 + "\n",
                "",
                f"private_key={PRIVATE_KEY_MARKER}\n",
            ),
            ("key", "=" + "1f" * 32 + "\n", "", f"key={PRIVATE_KEY_MARKER}\n"),
            (
                "auth: Bearer ",
                "fake.bearer-01\n",
                "auth: ",
                f"auth: Bearer {TOKEN_MARKER}\n",
            ),
            ("password=", "fake-pass\n", "", f"password={TOKEN_MARKER}\n"),
            (
                '{"api_key": "fa',
                'ke-api"}\n',
                "{",
                f'{{"api_key": "{TOKEN_MARKER}"}}\n',
            ),
            (
                "Your password: ",
                "fake-pass\n",
                "Your ",
                f"Your password: {TOKEN_MARKER}\n",
            ),
            (
                "private_key=0x" + "1f" * 16,
                "1f" * 16 + "\n",
                "",
                f"private_key={PRIVATE_KEY_MARKER}\n",
            ),
            (
                '{"key": "4c4c',
                "4c" * 30 + '"}\n',
                "{",
                f'{{"key": "{PRIVATE_KEY_MARKER}"}}\n',
            ),
            ("password=fake-p", "ass\n", "", f"password={TOKEN_MARKER}\n"),
            (
                "auth: Bearer fake.be",
                "arer-01\n",
                "auth: ",
                f"auth: Bearer {TOKEN_MARKER}\n",
            ),
            (
                "private_k",
                "ey=" + "1f" * 32 + "\n",
                "",
                f"private_key={PRIVATE_KEY_MARKER}\n",
            ),
            ("passw", "ord=fake-pass\n", "", f"password={TOKEN_MARKER}\n"),
            (
                "private_ke",
                "y=" + "1f" * 32 + "\n",
                "",
                f"private_key={PRIVATE_KEY_MARKER}\n",
            ),
            (
                "key=" + "7c" * 32 + "zoo ",
                " ".join(["zoo"] * 11) + "\n",
                f"key={PRIVATE_KEY_MARKER}",
                f"key={PRIVATE_KEY_MARKER}{SEED_PHRASE_MARKER}\n",
            ),
            (
                '{"',
                'password": "fake-pass"}\n',
                "{",
                f'{{"password": "{TOKEN_MARKER}"}}\n',
            ),
            (
                "auth: Bearer abc.token:",
                " x\n",
                "auth: ",
                f"auth: Bearer {TOKEN_MARKER}: x\n",
            ),
            (
                f"x {JWT}-abandon ability",
                " able about above absent absorb abstract absurd abuse access accident\n",
                "x ",
                f"x {TOKEN_MARKER}{SEED_PHRASE_MARKER}\n",
            ),
            (
                "private_key=0x" + "1f" * 32 + "pass",
                "word=fake-value\n",
                "",
                f"private_key={PRIVATE_KEY_MARKER}password={TOKEN_MARKER}\n",
            ),
            (
                '{"passw',
                'ord": "fake-pass"}\n',
                "{",
                f'{{"password": "{TOKEN_MARKER}"}}\n',
            ),
            (
                "auth: Bear",
                "er fake.bearer-01\n",
                "auth: ",
                f"auth: Bearer {TOKEN_MARKER}\n",
            ),
            (
                " ".join(SEED_12.split()[:11]) + " secret:",
                " fake-pass\n",
                "",
                f"{SEED_PHRASE_MARKER}\n",
            ),
            ("é" + SEED_12[:-2], SEED_12[-2:] + "\n", "é", f"é{SEED_PHRASE_MARKER}\n"),
            (f"jwt {JWT[:20]}", JWT[20:] + "\n", "jwt ", f"jwt {TOKEN_MARKER}\n"),
            (
                "got " + SEED_12[:30],
                SEED_12[30:] + "\n",
                "got ",
                f"got {SEED_PHRASE_MARKER}\n",
            ),
            (
                "got " + SEED_12[:29],
                SEED_12[29:] + "\n",
                "got ",
                f"got {SEED_PHRASE_MARKER}\n",
            ),
            (
                "cfg client_secr",
                "et=fakevalue1\n",
                "cfg ",
                f"cfg client_secret={TOKEN_MARKER}\n",
            ),
            (
                "cfg auth_tok",
                "en=fakevalue1\n",
                "cfg ",
                f"cfg auth_token={TOKEN_MARKER}\n",
            ),
            (
                "cfg my_api_k",
                "ey=fakevalue1\n",
                "cfg ",
                f"cfg my_api_key={TOKEN_MARKER}\n",
            ),
            (
                "x privatek",
                f"ey=0x{'1f' * 32}\n",
                "x ",
                f"x privatekey={PRIVATE_KEY_MARKER}\n",
            ),
        ],
    )
    def test_flush_keeps_back_what_a_rule_could_still_match(
        self, first: str, rest: str, written: str, expected: str
    ) -> None:
        """A flush keeps back a key label, secret name, Bearer, JWT or BIP-39 run the next write could complete."""
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write(first)
        stream.flush()
        assert out.getvalue() == written
        stream.write(rest)
        assert out.getvalue() == expected

    def test_flush_does_not_split_a_finished_held_value(self) -> None:
        """A finished held value whose end could begin another is kept back whole."""
        register_held_value("fake-held-0012", PASSWORD_KIND)
        register_held_value("0012-fake-held", PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("pw fake-held-0012")
        stream.flush()
        assert out.getvalue() == "pw "
        stream.write("\n")
        assert out.getvalue() == f"pw {LONG_HELD_MARKER}\n"

    @pytest.mark.parametrize(
        ("value", "kind", "written", "marker"),
        [
            (HELD_HEX, PRIVATE_KEY_KIND, "0x" + HELD_HEX, PRIVATE_KEY_MARKER),
            (LONG_HELD, PASSWORD_KIND, LONG_HELD, LONG_HELD_MARKER),
        ],
    )
    def test_flush_keeps_back_a_held_value_one_character_short(
        self, value: str, kind: str, written: str, marker: str
    ) -> None:
        """A held value missing only its last character, the longest tail checked, is kept back whole."""
        register_held_value(value, kind)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("k " + written[:-1])
        stream.flush()
        assert out.getvalue() == "k "
        stream.write(written[-1] + "\n")
        assert out.getvalue() == f"k {marker}\n"

    def test_flush_keeps_back_a_private_key_in_any_case(self) -> None:
        """A partial private key is kept back however its prefix and digits are cased."""
        register_held_value(HELD_HEX, PRIVATE_KEY_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("k 0X" + HELD_HEX[:20].upper())
        stream.flush()
        assert out.getvalue() == "k "
        stream.write(HELD_HEX[20:] + "\n")
        assert out.getvalue() == f"k {PRIVATE_KEY_MARKER}\n"

    @pytest.mark.parametrize("partial", ["FAKE_PIN=12", "FAKE_PIN: ", "FAKE_P"])
    def test_flush_keeps_back_a_short_env_value_from_its_name(
        self, partial: str
    ) -> None:
        """A short env value is matched after its name, so a partial line is kept back from the name on."""
        register_user_env_value("FAKE_PIN", "1234")
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write(f"env {partial}")
        stream.flush()
        assert out.getvalue() == "env "

    def test_close_writes_the_whole_partial_line(self) -> None:
        """Closing writes all of a partial line, so nothing is lost when output ends."""
        register_held_value(LONG_HELD, PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("pw fake-held-0010-")
        stream.close()
        assert out.getvalue() == "pw fake-held-0010-"
        assert stream.closed

    def test_process_exit_writes_every_partial_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """At exit each live stream writes its partial line in full; one failing stream does not stop the rest."""
        register_held_value(LONG_HELD, PASSWORD_KIND)
        failing = RedactingStream(
            MagicMock(closed=False, write=MagicMock(side_effect=OSError("closed")))
        )
        out = io.StringIO()
        stream = RedactingStream(out)
        failing.write("lost")
        stream.write("pw fake-held-0010-")
        live: "weakref.WeakSet[RedactingStream]" = weakref.WeakSet([failing, stream])
        monkeypatch.setattr(redaction, "_STREAMS", live)
        redaction._write_all_partial_lines()  # pylint: disable=protected-access
        assert out.getvalue() == "pw fake-held-0010-"
        assert not stream.closed

    def test_flush_keeps_the_partial_line_when_the_check_fails(
        self, registry: HeldValueRegistry
    ) -> None:
        """If finding the held-back tail fails, the partial line waits for the line end, and the failure is reported."""
        out = io.StringIO()
        stream = RedactingStream(out)
        raw_stderr = io.StringIO()
        with (
            patch.object(registry, "unfinished_start", side_effect=RuntimeError("x")),
            patch.object(sys, "__stderr__", raw_stderr),
        ):
            stream.write("partial")
            stream.flush()
        assert out.getvalue() == ""
        assert raw_stderr.getvalue().startswith("Output redaction failed (")
        stream.write("\n")
        assert out.getvalue() == "partial\n"

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
    @pytest.mark.filterwarnings("ignore::DeprecationWarning")
    def test_child_process_writes_after_fork(self, registry: HeldValueRegistry) -> None:
        """A child forked while another thread holds the stream and registry locks writes and exits."""
        register_held_value(LONG_HELD, PASSWORD_KIND)
        read_fd, write_fd = os.pipe()
        wrapped = os.fdopen(write_fd, "w")
        stream = RedactingStream(wrapped)
        stream.write("parent partial")
        release, holder = _hold_locks(
            stream._lock, registry._lock  # pylint: disable=protected-access
        )
        pid = os.fork()
        if pid == 0:  # pragma: no cover
            try:
                stream.write(f"child {LONG_HELD}\n")
                stream.flush()
            finally:
                os._exit(0)  # pylint: disable=protected-access
        release.set()
        holder.join(5)
        wrapped.close()
        status = _exit_status_within(pid, FORK_DEADLINE_SECONDS)
        with os.fdopen(read_fd) as child_output:
            written = child_output.read()
        assert status == 0, "child did not exit"
        assert written == f"child {LONG_HELD_MARKER}\n"

    def test_fork_reset_frees_locks_another_thread_holds(
        self, monkeypatch: pytest.MonkeyPatch, registry: HeldValueRegistry
    ) -> None:
        """After the fork reset, locks held by another thread no longer block, and the inherited partial line is dropped."""
        register_held_value(LONG_HELD, PASSWORD_KIND)
        out = io.StringIO()
        stream = RedactingStream(out)
        stream.write("parent partial")
        monkeypatch.setattr(redaction, "_STREAMS", weakref.WeakSet([stream]))
        monkeypatch.setattr(redaction, "_REGISTRIES", weakref.WeakSet([registry]))
        release, holder = _hold_locks(
            stream._lock, registry._lock  # pylint: disable=protected-access
        )
        try:
            redaction._reset_after_fork()  # pylint: disable=protected-access
            _finishes_within(lambda: stream.write(f"child {LONG_HELD}\n"))
        finally:
            release.set()
            holder.join(5)
        assert out.getvalue() == f"child {LONG_HELD_MARKER}\n"

    def test_concurrent_writes_keep_every_character_once(self) -> None:
        """Writers on several threads lose and repeat no text, and every held value is redacted."""
        register_held_value(LONG_HELD, PASSWORD_KIND)

        class YieldingStringIO(io.StringIO):
            """Lets other threads run inside every write."""

            def write(self, text: str) -> int:
                time.sleep(0.001)
                return super().write(text)

        out = YieldingStringIO()
        stream = RedactingStream(out)
        start = threading.Barrier(WRITER_THREADS)

        def write_lines(writer: int) -> None:
            start.wait()
            for line in range(LINES_PER_WRITER):
                for piece in (f"<{writer}.{line} ", LONG_HELD, ">", "\n"):
                    stream.write(piece)

        writers = [
            threading.Thread(target=write_lines, args=(writer,), daemon=True)
            for writer in range(WRITER_THREADS)
        ]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join(30)
        assert not any(writer.is_alive() for writer in writers)

        written = out.getvalue()
        expected = "".join(
            f"<{writer}.{line} >\n"
            for writer in range(WRITER_THREADS)
            for line in range(LINES_PER_WRITER)
        )
        assert LONG_HELD not in written
        assert written.count(LONG_HELD_MARKER) == WRITER_THREADS * LINES_PER_WRITER
        assert Counter(written.replace(LONG_HELD_MARKER, "")) == Counter(expected)
