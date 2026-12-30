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

"""Tests for operate.ledger.profiles module."""

import json
import re
import sys
import typing as t
import urllib.request
from unittest.mock import MagicMock, patch

import pytest
import requests
from autonomy.chain.base import registry_contracts
from web3 import Web3

from operate.bridge.providers.relay_provider import RELAY_DEFAULT_GAS
from operate.constants import NO_STAKING_PROGRAM_ID, ZERO_ADDRESS
from operate.ledger import (
    CHAINS,
    DEFAULT_RPCS,
    NATIVE_CURRENCY_DECIMALS,
    get_default_rpc,
)
from operate.ledger.profiles import (
    CONTRACTS,
    DECOUPLED_ACTIVITY_CHECKERS,
    DEFAULT_EOA_TOPUPS,
    DEFAULT_NEW_SAFE_FUNDS,
    DEFAULT_PRIORITY_MECH,
    DEFAULT_RECOVERY_TOPUPS,
    DUST,
    ERC20_TOKENS,
    ERC20_TOKENS_BY_CHAIN_ID,
    EXPLORER_URL,
    OLAS,
    PUSD,
    RETIRED_STAKING_PROGRAMS,
    STAKING,
    USDC,
    USDG,
    WRAPPED_NATIVE_ASSET,
    erc20_tokens_excluding_native_face,
    format_asset_amount,
    get_asset_decimals,
    get_asset_name,
    get_asset_symbol,
    get_staking_contract,
    has_retired_staking_programs,
    is_native_erc20_face,
    is_retired_staking_program,
    uses_decoupled_activity,
)
from operate.operate_types import Chain


class TestEvmChainTables:
    """Tests for per-chain tables that are indexed without a default."""

    @pytest.mark.parametrize(
        "chain",
        [chain for chain in CHAINS if chain != Chain.SOLANA],
        ids=lambda chain: chain.value,
    )
    def test_chain_present_in_mandatory_tables(self, chain: Chain) -> None:
        """Test every EVM chain in CHAINS has an entry in each mandatory table."""
        tables = {
            "CONTRACTS": CONTRACTS,
            "DEFAULT_RPCS": DEFAULT_RPCS,
            "OLAS": OLAS,
            "RELAY_DEFAULT_GAS": RELAY_DEFAULT_GAS,
            "STAKING": STAKING,
            "WRAPPED_NATIVE_ASSET": WRAPPED_NATIVE_ASSET,
            "DUST": DUST,
            "DEFAULT_NEW_SAFE_FUNDS": DEFAULT_NEW_SAFE_FUNDS,
            "DEFAULT_EOA_TOPUPS": DEFAULT_EOA_TOPUPS,
            "DEFAULT_RECOVERY_TOPUPS": DEFAULT_RECOVERY_TOPUPS,
            "EXPLORER_URL": EXPLORER_URL,
        }
        missing = [name for name, table in tables.items() if chain not in table]
        assert not missing


class TestGetAssetName:
    """Tests for get_asset_name function."""

    def test_zero_address_returns_native_denom(self) -> None:
        """Test ZERO_ADDRESS returns the chain's native currency denom."""
        result = get_asset_name(Chain.GNOSIS, ZERO_ADDRESS)
        assert result == "xDAI"

    def test_wrapped_native_asset_returns_w_prefixed(self) -> None:
        """Test wrapped native asset address returns 'W{denom}'."""
        wrapped_address = WRAPPED_NATIVE_ASSET[Chain.GNOSIS]
        result = get_asset_name(Chain.GNOSIS, wrapped_address)
        assert result == "WxDAI"

    def test_known_erc20_returns_symbol(self) -> None:
        """Test a known ERC20 token address returns its symbol."""
        olas_address = OLAS[Chain.ETHEREUM]
        result = get_asset_name(Chain.ETHEREUM, olas_address)
        assert result == "OLAS"

    @pytest.mark.parametrize(
        ("tokens", "name"),
        [(OLAS, "OLAS"), (USDC, "USDC"), (WRAPPED_NATIVE_ASSET, "WETH")],
    )
    @pytest.mark.parametrize("respell", [str.lower, str.swapcase])
    def test_known_token_is_named_whatever_its_spelling(
        self,
        tokens: t.Dict[Chain, str],
        name: str,
        respell: t.Callable[[str], str],
    ) -> None:
        """Letter case does not matter when naming a known token."""
        address = "0x" + respell(tokens[Chain.ETHEREUM][2:])
        assert get_asset_name(Chain.ETHEREUM, address) == name

    @pytest.mark.parametrize(
        "unknown", ["0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef", ""]
    )
    def test_unknown_address_returns_address_itself(self, unknown: str) -> None:
        """Test an unknown address is returned unchanged."""
        result = get_asset_name(Chain.GNOSIS, unknown)
        assert result == unknown


def test_token_tables_use_checksum_spelling() -> None:
    """Known tokens are matched by exact text, so each is in checksum spelling."""
    addresses = {addr for tokens in ERC20_TOKENS.values() for addr in tokens.values()}
    assert {addr for addr in addresses if not Web3.is_checksum_address(addr)} == set()


class TestGetAssetSymbol:
    """Tests for get_asset_symbol function."""

    def test_known_token_uses_static_name_without_rpc(self) -> None:
        """A token in the known maps is named without an on-chain call."""
        with patch.object(registry_contracts.erc20, "get_instance") as get_instance:
            assert get_asset_symbol(Chain.ETHEREUM, OLAS[Chain.ETHEREUM]) == "OLAS"
        get_instance.assert_not_called()

    def test_unknown_token_reads_symbol_on_chain_once(self) -> None:
        """An unknown token's symbol() is read on-chain and cached."""
        mock_instance = MagicMock()
        mock_instance.functions.symbol.return_value.call.return_value = "FOO"
        fake_erc20 = "0xFAKEERC20TOKENADDRESS0000000000000000101"

        with patch.object(
            registry_contracts.erc20, "get_instance", return_value=mock_instance
        ) as get_instance:
            assert get_asset_symbol(Chain.GNOSIS, fake_erc20) == "FOO"
            assert get_asset_symbol(Chain.GNOSIS, fake_erc20) == "FOO"

        get_instance.assert_called_once()

    def test_unreadable_symbol_returns_none_and_is_retried(self) -> None:
        """A failed read yields None and is not cached."""
        mock_instance = MagicMock()
        mock_instance.functions.symbol.return_value.call.side_effect = [
            ValueError("execution reverted"),
            "BAR",
        ]
        fake_erc20 = "0xFAKEERC20TOKENADDRESS0000000000000000102"

        with patch.object(
            registry_contracts.erc20, "get_instance", return_value=mock_instance
        ):
            assert get_asset_symbol(Chain.GNOSIS, fake_erc20) is None
            assert get_asset_symbol(Chain.GNOSIS, fake_erc20) == "BAR"

    def test_empty_symbol_returns_none(self) -> None:
        """An empty on-chain symbol is treated as unreadable."""
        mock_instance = MagicMock()
        mock_instance.functions.symbol.return_value.call.return_value = ""
        fake_erc20 = "0xFAKEERC20TOKENADDRESS0000000000000000103"

        with patch.object(
            registry_contracts.erc20, "get_instance", return_value=mock_instance
        ):
            assert get_asset_symbol(Chain.GNOSIS, fake_erc20) is None


class TestGetAssetDecimals:
    """Tests for get_asset_decimals function."""

    def test_zero_address_returns_native_decimals(self) -> None:
        """Test ZERO_ADDRESS returns NATIVE_CURRENCY_DECIMALS without RPC call."""
        result = get_asset_decimals(Chain.BASE, ZERO_ADDRESS)
        assert result == NATIVE_CURRENCY_DECIMALS

    def test_erc20_address_calls_contract_decimals(self) -> None:
        """Test ERC20 address triggers on-chain decimals() call."""
        mock_instance = MagicMock()
        mock_instance.functions.decimals.return_value.call.return_value = 6

        # Use a unique fake address so the @cache does not return a previously stored result
        fake_erc20 = "0xFAKEERC20TOKENADDRESS0000000000000000001"

        with patch.object(
            registry_contracts.erc20,
            "get_instance",
            return_value=mock_instance,
        ):
            result = get_asset_decimals(Chain.GNOSIS, fake_erc20)

        assert result == 6


class TestFormatAssetAmount:
    """Tests for format_asset_amount function."""

    def test_format_native_amount_gnosis(self) -> None:
        """Test format_asset_amount returns human-readable string for native token."""
        # 1.5 xDAI = 1.5 * 10^18 wei
        amount = int(1.5 * 10**18)
        result = format_asset_amount(Chain.GNOSIS, ZERO_ADDRESS, amount)
        assert "1.5000" in result
        assert "xDAI" in result


class TestGetStakingContract:
    """Tests for get_staking_contract function."""

    def test_none_staking_program_id_returns_none(self) -> None:
        """Test None staking_program_id returns None."""
        result = get_staking_contract("gnosis", None)
        assert result is None

    def test_no_staking_program_id_returns_none(self) -> None:
        """Test NO_STAKING_PROGRAM_ID returns None."""
        result = get_staking_contract("gnosis", NO_STAKING_PROGRAM_ID)
        assert result is None

    def test_known_staking_program_returns_contract_address(self) -> None:
        """Test a known staking program ID returns its contract address."""
        result = get_staking_contract("gnosis", "pearl_alpha")
        assert result == "0xEE9F19b5DF06c7E8Bfc7B28745dcf944C504198A"

    def test_unknown_staking_program_returns_program_id(self) -> None:
        """Test an unknown staking program ID is returned unchanged."""
        result = get_staking_contract("gnosis", "not_a_real_program_xyz")
        assert result == "not_a_real_program_xyz"


class TestRetiredStakingPrograms:
    """Tests for RETIRED_STAKING_PROGRAMS and is_retired_staking_program."""

    def test_retired_list_is_exactly_the_scoped_one(self) -> None:
        """Pins the retired list so an id can't be added or dropped unnoticed."""
        assert RETIRED_STAKING_PROGRAMS == {
            Chain.GNOSIS: frozenset(
                {
                    "pearl_alpha",
                    "pearl_beta",
                    "pearl_beta_2",
                    "pearl_beta_3",
                    "pearl_beta_4",
                    "pearl_beta_5",
                    "pearl_beta_6",
                    "pearl_beta_mech_marketplace",
                    "pearl_beta_mech_marketplace_1",
                    "pearl_beta_mech_marketplace_2",
                    "pearl_beta_mech_marketplace_3",
                    "pearl_beta_mech_marketplace_4",
                    "pearl_beta_mech_marketplace_5",
                    "pearl_beta_mech_marketplace_6",
                    "pearl_beta_mech_marketplace_7",
                    "pearl_beta_mech_marketplace_8",
                    "omenstrat_i",
                    "omenstrat_ii",
                    "omenstrat_iii",
                    "omenstrat_iv",
                    "omenstrat_v",
                    "omenstrat_vi",
                    "omenstrat_vii",
                    "quickstart_beta_hobbyist",
                    "quickstart_beta_hobbyist_2",
                    "quickstart_beta_expert",
                    "quickstart_beta_expert_2",
                    "quickstart_beta_expert_3",
                    "quickstart_beta_expert_4",
                    "quickstart_beta_expert_5",
                    "quickstart_beta_expert_6",
                    "quickstart_beta_expert_7",
                    "quickstart_beta_expert_8",
                    "quickstart_beta_expert_9",
                    "quickstart_beta_expert_10",
                    "quickstart_beta_expert_11",
                    "quickstart_beta_expert_12",
                    "quickstart_beta_expert_15_mech_marketplace",
                    "quickstart_beta_expert_16_mech_marketplace",
                    "quickstart_beta_expert_17_mech_marketplace",
                    "quickstart_beta_expert_18_mech_marketplace",
                    "quickstart_beta_mech_marketplace_expert_1",
                    "quickstart_beta_mech_marketplace_expert_2",
                    "quickstart_beta_mech_marketplace_expert_3",
                    "quickstart_beta_mech_marketplace_expert_4",
                    "quickstart_beta_mech_marketplace_expert_5",
                    "quickstart_beta_mech_marketplace_expert_6",
                    "quickstart_beta_mech_marketplace_expert_7",
                    "quickstart_beta_mech_marketplace_expert_8",
                    "quickstart_beta_mech_marketplace_expert_9",
                    "quickstart_beta_mech_marketplace_expert_10",
                    "quickstart_beta_mech_marketplace_expert_11",
                    "quickstart_beta_mech_marketplace_expert_12",
                    "quickstart_beta_mech_marketplace_expert_13",
                }
            ),
            Chain.POLYGON: frozenset(
                {
                    "polygon_beta_1",
                    "polygon_beta_2",
                    "polygon_beta_3",
                    "polystrat_i",
                    "polystrat_ii",
                    "polystrat_iii",
                    "polystrat_iv",
                    "polystrat_v",
                    "polystrat_vi",
                }
            ),
            Chain.OPTIMISM: frozenset(
                {
                    "optimus_alpha_2",
                    "optimus_alpha_3",
                    "optimus_alpha_4",
                    "optimus_i",
                    "optimus_ii",
                    "optimus_iii",
                }
            ),
            Chain.BASE: frozenset(
                {
                    "basius_i",
                    "basius_ii",
                    "basius_iii",
                    "meme_base_alpha_2",
                    "agents_fun_1",
                    "agents_fun_2",
                    "agents_fun_3",
                    "pett_ai_agent_2",
                    "pett_ai_agent_3",
                    "pett_ai_agent_4",
                }
            ),
            Chain.MODE: frozenset(
                {
                    "optimus_alpha",
                    "modius_alpha",
                    "modius_alpha_2",
                    "modius_alpha_3",
                    "modius_alpha_4",
                }
            ),
        }

    @pytest.mark.parametrize(
        ("chain", "expected"),
        [
            (Chain.GNOSIS, True),
            ("polygon", True),
            (Chain.MODE, True),
            (Chain.CELO, False),
            (Chain.ETHEREUM, False),
        ],
    )
    def test_has_retired_staking_programs(
        self, chain: t.Union[Chain, str], expected: bool
    ) -> None:
        """Only chains with a retired program report one."""
        assert has_retired_staking_programs(chain) is expected

    def test_retired_ids_are_real_programs(self) -> None:
        """Every retired id is a registered program on its chain."""
        for chain, retired in RETIRED_STAKING_PROGRAMS.items():
            unknown = retired - set(STAKING[chain])
            assert not unknown, f"{chain.value}: {sorted(unknown)}"

    @pytest.mark.parametrize(
        ("chain", "program_id", "expected"),
        [
            (Chain.GNOSIS, "pearl_alpha", True),
            (Chain.GNOSIS, "pearl_beta_mech_marketplace_8", True),
            (Chain.GNOSIS, "omenstrat_vii", True),
            (Chain.GNOSIS, "omenstrat_viii", False),
            (Chain.GNOSIS, "quickstart_beta_hobbyist", True),
            (Chain.GNOSIS, "quickstart_beta_expert_18_mech_marketplace", True),
            (Chain.GNOSIS, "quickstart_beta_mech_marketplace_expert_13", True),
            (Chain.GNOSIS, "mech_marketplace", False),
            (Chain.POLYGON, "polygon_beta_3", True),
            (Chain.POLYGON, "polystrat_vi", True),
            (Chain.POLYGON, "polystrat_vii", False),
            (Chain.OPTIMISM, "optimus_alpha_1", False),
            (Chain.OPTIMISM, "optimus_alpha_2", True),
            (Chain.OPTIMISM, "optimus_iii", True),
            (Chain.OPTIMISM, "optimus_iv", False),
            (Chain.BASE, "basius_iii", True),
            (Chain.BASE, "basius_iv", False),
            (Chain.BASE, "agents_fun_1", True),
            (Chain.BASE, "agents_fun_3", True),
            (Chain.BASE, "pett_ai_agent_2", True),
            (Chain.BASE, "pett_ai_agent_3", True),
            (Chain.BASE, "pett_ai_agent_4", True),
            (Chain.BASE, "meme_base_alpha_2", True),
            (Chain.BASE, "meme_base_beta", False),
            (Chain.BASE, "pett_ai_agent_1", False),
            (Chain.MODE, "modius_alpha", True),
            (Chain.MODE, "optimus_alpha", True),
            (Chain.MODE, "modius_alpha_2", True),
            (Chain.MODE, "modius_alpha_4", True),
            (Chain.GNOSIS, None, False),
            # Retired, but on another chain.
            (Chain.POLYGON, "omenstrat_i", False),
            (Chain.BASE, "optimus_iii", False),
        ],
    )
    def test_is_retired_staking_program(
        self, chain: Chain, program_id: t.Optional[str], expected: bool
    ) -> None:
        """Only the listed programs are retired, on their own chain."""
        assert is_retired_staking_program(chain, program_id) is expected

    @pytest.mark.parametrize(
        "address",
        [
            # omenstrat_vii, as entered in quickstart's custom contract prompt.
            "0xB801FD1728Eef27418FE03720b1FF3E769F35152",
            "0xb801fd1728eef27418fe03720b1ff3e769f35152",
        ],
    )
    def test_matches_a_retired_program_by_its_address(self, address: str) -> None:
        """A retired program given by its contract address is retired too."""
        assert STAKING[Chain.GNOSIS]["omenstrat_vii"].lower() == address.lower()
        assert is_retired_staking_program(Chain.GNOSIS, address) is True

    def test_matches_a_retired_quickstart_program_by_its_address(self) -> None:
        """Quickstart's custom contract option cannot reach a retired quickstart_beta_* program."""
        address = STAKING[Chain.GNOSIS]["quickstart_beta_mech_marketplace_expert_2"]
        assert is_retired_staking_program(Chain.GNOSIS, address) is True

    def test_a_retired_address_counts_only_on_its_own_chain(self) -> None:
        """Another chain's retired program address is not retired here."""
        assert (
            is_retired_staking_program(
                Chain.POLYGON, STAKING[Chain.GNOSIS]["omenstrat_vii"]
            )
            is False
        )

    def test_a_live_program_address_is_not_retired(self) -> None:
        """A live program's address, or an unknown one, is not retired."""
        assert (
            is_retired_staking_program(
                Chain.GNOSIS, STAKING[Chain.GNOSIS]["omenstrat_viii"]
            )
            is False
        )
        assert (
            is_retired_staking_program(
                Chain.GNOSIS, "0x0000000000000000000000000000000000000001"
            )
            is False
        )

    def test_accepts_the_chain_as_a_string(self) -> None:
        """Service configs key chains by their string value."""
        assert is_retired_staking_program("gnosis", "omenstrat_i") is True

    @pytest.mark.parametrize(
        ("chain", "program_id", "address"),
        [
            # The scope's table of new programs.
            (
                Chain.GNOSIS,
                "omenstrat_viii",
                "0x9C254A169D71cFF6766D9702425Ec467B62B95EC",
            ),
            (
                Chain.GNOSIS,
                "omenstrat_ix",
                "0x36CB5b4e6befc5Cc3f6801Cc290C3d9148f6D7Cf",
            ),
            (Chain.GNOSIS, "omenstrat_x", "0xd467492f65FCA11786982b9743ed4E1F79cE81A1"),
            (
                Chain.POLYGON,
                "polystrat_vii",
                "0x1eFb70d9e7ec63F7CC51BF684E3e4AF54eF3CE46",
            ),
            (
                Chain.POLYGON,
                "polystrat_viii",
                "0x003685C1F4B978e4D975D2457f707e8d6Eedc62E",
            ),
            (
                Chain.POLYGON,
                "polystrat_ix",
                "0x1674997dA73Bfb3116aC251fF9E1dB2905D18223",
            ),
            (
                Chain.OPTIMISM,
                "optimus_iv",
                "0xaDa8AFB446576483B791f58Da33b20ebd217c1fE",
            ),
            (Chain.OPTIMISM, "optimus_v", "0x767F4101183Ca56325270facbF0FcdDFEfd043aA"),
            (
                Chain.OPTIMISM,
                "optimus_vi",
                "0x307a23a821f7B837308cfd7673650674B5780b36",
            ),
            (Chain.BASE, "basius_iv", "0x180E4A9A59BA5B6817fA0668A864343147E8A63b"),
            (Chain.BASE, "basius_v", "0xad7f7DE6909f1DE49c14F4003d37485A02012159"),
            (Chain.BASE, "basius_vi", "0x3639E1C2F9a7FF11aAdD239Cd778A7b5af39820b"),
        ],
    )
    def test_new_programs_are_registered(
        self, chain: Chain, program_id: str, address: str
    ) -> None:
        """The replacement programs are registered at their contract addresses."""
        assert STAKING[chain][program_id] == address


class TestUsesDecoupledActivity:
    """Tests for uses_decoupled_activity function."""

    def test_v2_checker_returns_true(self) -> None:
        """Test the chain's V2 checker is recognised as decoupled."""
        assert uses_decoupled_activity(
            Chain.GNOSIS, DECOUPLED_ACTIVITY_CHECKERS[Chain.GNOSIS]
        )

    def test_checker_match_is_case_insensitive(self) -> None:
        """Test a non-checksummed V2 checker address still matches."""
        assert uses_decoupled_activity(
            Chain.BASE, DECOUPLED_ACTIVITY_CHECKERS[Chain.BASE].lower()
        )

    def test_v1_checker_returns_false(self) -> None:
        """Test a legacy V1 checker is not recognised as decoupled."""
        assert not uses_decoupled_activity(
            Chain.GNOSIS, "0x155547857680A6D51bebC5603397488988DEb1c8"
        )

    def test_other_chains_v2_checker_returns_false(self) -> None:
        """Test the match is chain-scoped.

        Gnosis quickstart_beta_expert_4 (V1) reuses the address that is Base's
        V2 checker, so a chain-agnostic lookup would wrongly enable offchain
        dispatch for it.
        """
        assert not uses_decoupled_activity(
            Chain.GNOSIS, DECOUPLED_ACTIVITY_CHECKERS[Chain.BASE]
        )

    def test_none_activity_checker_returns_false(self) -> None:
        """Test a missing activity checker is not decoupled."""
        assert not uses_decoupled_activity(Chain.GNOSIS, None)

    def test_zero_address_returns_false(self) -> None:
        """Test the fallback ZERO_ADDRESS checker is not decoupled."""
        assert not uses_decoupled_activity(Chain.GNOSIS, ZERO_ADDRESS)

    def test_chain_without_v2_checker_returns_false(self) -> None:
        """Test a chain with no registered V2 checker is never decoupled."""
        assert Chain.MODE not in DECOUPLED_ACTIVITY_CHECKERS
        assert not uses_decoupled_activity(
            Chain.MODE, DECOUPLED_ACTIVITY_CHECKERS[Chain.GNOSIS]
        )


PUSD_ADDRESS = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"


class TestPUSDRegistration:
    """Tests for pUSD token registration in profiles."""

    def test_pusd_constant_has_polygon_entry(self) -> None:
        """PUSD dict must contain the Polygon address."""
        assert PUSD[Chain.POLYGON] == PUSD_ADDRESS

    def test_pusd_registered_in_erc20_tokens(self) -> None:
        """The 'pUSD' key must appear in ERC20_TOKENS."""
        assert "pUSD" in ERC20_TOKENS

    def test_pusd_erc20_tokens_value_matches_constant(self) -> None:
        """ERC20_TOKENS['pUSD'] must be the same dict as the PUSD constant."""
        assert ERC20_TOKENS["pUSD"] is PUSD

    def test_get_asset_name_resolves_pusd_on_polygon(self) -> None:
        """get_asset_name must return 'pUSD' for the Polygon pUSD address."""
        # get_asset_name is @cached; call with a fresh address to avoid cache collision
        result = get_asset_name(Chain.POLYGON, PUSD_ADDRESS)
        assert result == "pUSD"

    def test_pusd_address_in_erc20_tokens_by_chain_id(self) -> None:
        """The pUSD address must appear in ERC20_TOKENS_BY_CHAIN_ID for the Polygon chain ID."""
        polygon_id = Chain.POLYGON.id
        assert PUSD_ADDRESS in ERC20_TOKENS_BY_CHAIN_ID[polygon_id]


USDG_ADDRESSES = {
    Chain.ETHEREUM: "0xe343167631d89B6Ffc58B88d6b7fB0228795491D",
    Chain.ROBINHOOD: "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168",
}


class TestUSDGRegistration:
    """Tests for USDG token registration in profiles."""

    def test_usdg_registered_in_erc20_tokens(self) -> None:
        """ERC20_TOKENS['USDG'] must be the USDG constant with the expected chains."""
        assert ERC20_TOKENS["USDG"] is USDG
        assert USDG == USDG_ADDRESSES

    @pytest.mark.parametrize(
        "chain", list(USDG_ADDRESSES), ids=lambda chain: chain.value
    )
    def test_usdg_resolves_on_chain(self, chain: Chain) -> None:
        """get_asset_name and ERC20_TOKENS_BY_CHAIN_ID must both know the USDG address."""
        assert get_asset_name(chain, USDG_ADDRESSES[chain]) == "USDG"
        assert USDG_ADDRESSES[chain] in ERC20_TOKENS_BY_CHAIN_ID[chain.id]


# --- staking_program_id convention (see the STAKING docstring in profiles.py) ---

#: Matches a well-formed lower_snake_case id: lowercase alphanumerics in groups
#: joined by single underscores, with no leading/trailing/double underscores.
_STAKING_ID_FORMAT = re.compile(r"^[a-z0-9]+(_[a-z0-9]+)*$")

#: Existing ids whose slug does not equal their on-chain metadata name. These
#: predate the convention and are frozen for backward compatibility (the id is
#: hardcoded in the frontend and persisted on users' machines), so they are
#: grandfathered out of the slug-matches-name check. Do NOT add new entries
#: here: a new contract should instead be given an id that matches its slug.
_LEGACY_STAKING_ID_EXCEPTIONS: t.Dict[Chain, t.Set[str]] = {
    Chain.GNOSIS: {
        "quickstart_beta_expert_15_mech_marketplace",
        "quickstart_beta_expert_16_mech_marketplace",
        "quickstart_beta_expert_17_mech_marketplace",
        "quickstart_beta_expert_18_mech_marketplace",
        "pearl_beta_mech_marketplace_1",
        "pearl_beta_mech_marketplace_2",
        "pearl_beta_mech_marketplace_3",
        "pearl_beta_mech_marketplace_4",
        "pearl_beta_mech_marketplace_5",
        "pearl_beta_mech_marketplace_6",
        "pearl_beta_mech_marketplace_7",
        "pearl_beta_mech_marketplace_8",
        "mech_marketplace",
    },
    Chain.OPTIMISM: {
        "optimus_alpha_1",
        "optimus_alpha_2",
        "optimus_alpha_3",
        "optimus_alpha_4",
    },
    Chain.BASE: {
        "meme_base_alpha_2",
        "meme_base_beta",
        "meme_base_beta_2",
        "meme_base_beta_3",
        "pett_ai_agent_1",
        "pett_ai_agent_2",
        "pett_ai_agent_3",
        "pett_ai_agent_4",
    },
    Chain.CELO: {
        "meme_celo_alpha_2",
    },
    Chain.MODE: {
        "modius_alpha_2",
        "modius_alpha_3",
        "modius_alpha_4",
    },
    Chain.POLYGON: {
        "polygon_beta_1",
        "polygon_beta_2",
        "polygon_beta_3",
    },
}

_METADATA_HASH_ABI = [
    {
        "inputs": [],
        "name": "metadataHash",
        "outputs": [{"type": "bytes32"}],
        "stateMutability": "view",
        "type": "function",
    }
]

_IPFS_GATEWAYS = (
    "https://gateway.autonolas.tech/ipfs/",
    "https://ipfs.io/ipfs/",
    "https://cloudflare-ipfs.com/ipfs/",
    "https://dweb.link/ipfs/",
)


class _MetadataUnavailable(Exception):
    """Raised when on-chain/IPFS metadata cannot be retrieved (transient)."""


_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

#: Flattened (chain, staking_program_id, address) triples across every chain.
_STAKING_ENTRIES = [
    (chain, program_id, address)
    for chain, programs in STAKING.items()
    for program_id, address in programs.items()
]


def _slugify(name: str) -> str:
    """Lower_snake_case slug of a metadata name (the documented convention)."""
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _base58(data: bytes) -> str:
    """Minimal base58 (btc alphabet) encoder for building an IPFS CIDv0."""
    number = int.from_bytes(data, "big")
    encoded = ""
    while number > 0:
        number, remainder = divmod(number, 58)
        encoded = _BASE58_ALPHABET[remainder] + encoded
    leading_zeros = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading_zeros + encoded


def _onchain_metadata_name(chain: Chain, address: str) -> str:
    """Read metadataHash() on-chain and resolve the metadata's ``name`` via IPFS.

    Tries several gateways for endpoint diversity; raises _MetadataUnavailable
    on RPC/IPFS failure so the caller can skip rather than fail CI when a
    public endpoint is unreachable or blocked.
    """
    try:
        w3 = Web3(Web3.HTTPProvider(get_default_rpc(chain)))
        contract = w3.eth.contract(
            address=Web3.to_checksum_address(address), abi=_METADATA_HASH_ABI
        )
        metadata_hash = contract.functions.metadataHash().call()
    except Exception as error:  # pylint: disable=broad-except
        raise _MetadataUnavailable(
            f"RPC metadataHash() failed for {chain.value} {address}: {error}"
        )
    # bytes32 sha2-256 digest -> CIDv0 (prepend the 0x1220 multihash prefix).
    cid = _base58(b"\x12\x20" + metadata_hash)
    last_error: t.Optional[Exception] = None
    for gateway in _IPFS_GATEWAYS:
        try:
            # Gateways are fixed https:// constants, so the scheme is safe.
            with urllib.request.urlopen(  # nosec B310
                gateway + cid, timeout=30
            ) as response:
                return json.loads(response.read())["name"]
        except (OSError, ValueError, KeyError) as error:
            # Gateway/parse failure -> try the next gateway.
            last_error = error
    raise _MetadataUnavailable(
        f"Could not fetch staking metadata for {chain.value} {address} "
        f"(cid {cid}): {last_error}"
    )


_ACTIVITY_CHECKER_ABI = [
    {
        "inputs": [],
        "name": "activityChecker",
        "outputs": [{"type": "address"}],
        "stateMutability": "view",
        "type": "function",
    }
]

_MECH_MARKETPLACE_ABI = [
    {
        "inputs": [],
        "name": "mechMarketplace",
        "outputs": [{"type": "address"}],
        "stateMutability": "view",
        "type": "function",
    }
]

_DECOUPLED_PROGRAMS: t.Dict[Chain, t.Set[str]] = {
    Chain.GNOSIS: {
        "omenstrat_i",
        "omenstrat_ii",
        "omenstrat_iii",
        "omenstrat_iv",
        "omenstrat_v",
        "omenstrat_vi",
        "omenstrat_vii",
        "omenstrat_viii",
        "omenstrat_ix",
        "omenstrat_x",
        "connect_i",
        "connect_ii",
    },
    Chain.BASE: {
        "basius_i",
        "basius_ii",
        "basius_iii",
        "basius_iv",
        "basius_v",
        "basius_vi",
    },
    Chain.OPTIMISM: {
        "optimus_i",
        "optimus_ii",
        "optimus_iii",
        "optimus_iv",
        "optimus_v",
        "optimus_vi",
    },
    Chain.POLYGON: {
        "polystrat_i",
        "polystrat_ii",
        "polystrat_iii",
        "polystrat_iv",
        "polystrat_v",
        "polystrat_vi",
        "polystrat_vii",
        "polystrat_viii",
        "polystrat_ix",
    },
    Chain.ROBINHOOD: {"connect_i", "connect_ii", "connect_iii"},
}

_DECOUPLED_ENTRIES = [
    (chain, program_id, address)
    for chain, program_id, address in _STAKING_ENTRIES
    if chain in DECOUPLED_ACTIVITY_CHECKERS
]


def _onchain_activity_checker(chain: Chain, address: str) -> str:
    """Read activityChecker() off the staking contract."""
    w3 = Web3(Web3.HTTPProvider(get_default_rpc(chain)))
    contract = w3.eth.contract(
        address=Web3.to_checksum_address(address), abi=_ACTIVITY_CHECKER_ABI
    )
    return contract.functions.activityChecker().call()


def _onchain_mech_marketplace(chain: Chain, address: str) -> str:
    """Read mechMarketplace() off the activity checker."""
    w3 = Web3(Web3.HTTPProvider(get_default_rpc(chain)))
    contract = w3.eth.contract(
        address=Web3.to_checksum_address(address), abi=_MECH_MARKETPLACE_ABI
    )
    return contract.functions.mechMarketplace().call()


class TestDecoupledActivityCheckers:
    """Pin DECOUPLED_ACTIVITY_CHECKERS against the real staking programs."""

    def test_decoupled_programs_reference_real_ids(self) -> None:
        """The decoupled program allowlist must not name unknown ids (offline)."""
        for chain, programs in _DECOUPLED_PROGRAMS.items():
            unknown = programs - set(STAKING.get(chain, {}))
            assert (
                not unknown
            ), f"{chain.value} decoupled list references unknown ids: {sorted(unknown)}"

    def test_every_configured_chain_has_decoupled_programs(self) -> None:
        """Each chain with a V2 checker must have decoupled programs (offline)."""
        assert set(DECOUPLED_ACTIVITY_CHECKERS) == set(_DECOUPLED_PROGRAMS)

    @pytest.mark.integration
    @pytest.mark.parametrize(
        ("chain", "program_id", "address"),
        _DECOUPLED_ENTRIES,
        ids=[
            f"{chain.value}-{program_id}" for chain, program_id, _ in _DECOUPLED_ENTRIES
        ],
    )
    def test_v2_checker_matches_decoupled_programs(
        self, chain: Chain, program_id: str, address: str
    ) -> None:
        """A program runs the configured V2 checker iff it is decoupled-activity.

        USE_OFFCHAIN is derived from this address match, and enabling offchain
        dispatch on a V1 program silently stops its rewards, so both directions
        matter.

        Only transport failures skip. A contract-level error (BadFunctionCallOutput)
        means the configured address has no staking contract on the chain the RPC
        serves, which is exactly what this test exists to catch, so it fails.
        """
        try:
            checker = _onchain_activity_checker(chain, address)
        except requests.exceptions.RequestException as error:
            pytest.skip(f"RPC unreachable for {chain.value}: {error}")

        expected_decoupled = program_id in _DECOUPLED_PROGRAMS[chain]
        assert uses_decoupled_activity(chain, checker) == expected_decoupled, (
            f"{chain.value} {program_id} on-chain activity checker {checker} "
            f"{'does not match' if expected_decoupled else 'unexpectedly matches'} "
            f"the configured V2 checker {DECOUPLED_ACTIVITY_CHECKERS[chain]}."
        )


class TestDefaultPriorityMech:
    """Pin DEFAULT_PRIORITY_MECH against the marketplaces the V2 checkers use."""

    @pytest.mark.integration
    @pytest.mark.parametrize(
        ("chain", "checker"),
        list(DECOUPLED_ACTIVITY_CHECKERS.items()),
        ids=[chain.value for chain in DECOUPLED_ACTIVITY_CHECKERS],
    )
    def test_checker_marketplace_has_a_default_priority_mech(
        self, chain: Chain, checker: str
    ) -> None:
        """A missing key makes get_mech_configs fall back to no marketplace, silently."""
        try:
            marketplace = _onchain_mech_marketplace(chain, checker)
        except requests.exceptions.RequestException as error:
            pytest.skip(f"RPC unreachable for {chain.value}: {error}")

        assert marketplace in DEFAULT_PRIORITY_MECH, (
            f"{chain.value} checker {checker} uses marketplace {marketplace}, "
            "which has no DEFAULT_PRIORITY_MECH entry."
        )


class TestStakingProgramIdConvention:
    """Enforce the staking_program_id naming convention documented on STAKING."""

    def test_ids_are_lower_snake_case(self) -> None:
        """Every staking_program_id must be well-formed lower_snake_case (offline)."""
        malformed = [
            f"{chain.value}:{program_id}"
            for chain, program_id, _ in _STAKING_ENTRIES
            if not _STAKING_ID_FORMAT.match(program_id)
        ]
        assert not malformed, f"staking ids are not lower_snake_case: {malformed}"

    def test_legacy_exceptions_reference_real_ids(self) -> None:
        """The grandfathering allowlist must not contain stale/unknown ids (offline)."""
        for chain, exceptions in _LEGACY_STAKING_ID_EXCEPTIONS.items():
            known = set(STAKING.get(chain, {}))
            unknown = exceptions - known
            assert (
                not unknown
            ), f"{chain.value} legacy exceptions reference unknown ids: {sorted(unknown)}"

    @pytest.mark.integration
    @pytest.mark.skipif(
        sys.platform != "linux",
        reason="OS-independent on-chain/IPFS check; run once on Linux",
    )
    @pytest.mark.parametrize(
        ("chain", "program_id", "address"),
        _STAKING_ENTRIES,
        ids=[
            f"{chain.value}-{program_id}" for chain, program_id, _ in _STAKING_ENTRIES
        ],
    )
    def test_id_matches_onchain_metadata_name(
        self, chain: Chain, program_id: str, address: str
    ) -> None:
        """A staking_program_id must equal the slug of its on-chain metadata name.

        Existing divergent ids are frozen for backward compatibility and are
        grandfathered via _LEGACY_STAKING_ID_EXCEPTIONS; any newly added
        contract must satisfy ``id == lower_snake_case(metadata["name"])``.

        Skips (rather than fails) when the public RPC/IPFS endpoint is
        unreachable or blocked (e.g. CI runners get HTTP 401 from some public
        RPCs), so the convention is enforced whenever the data is reachable
        without redding CI on infrastructure we do not control.
        """
        if program_id in _LEGACY_STAKING_ID_EXCEPTIONS.get(chain, set()):
            pytest.skip(f"{program_id} is a grandfathered legacy id")

        try:
            name = _onchain_metadata_name(chain, address)
        except _MetadataUnavailable as error:
            pytest.skip(str(error))
        slug = _slugify(name)
        if not slug:
            raise ValueError(
                f"on-chain metadata name is empty for {chain.value} {address!r}"
            )
        assert program_id == slug, (
            f"{chain.value} staking id {program_id!r} does not match the slug "
            f"{slug!r} of its on-chain metadata name {name!r}. Either fix the id "
            f"or (only for a pre-existing frozen id) add it to "
            f"_LEGACY_STAKING_ID_EXCEPTIONS."
        )


#: Addresses per autonolas-registries#343 (``5d5b1f1``).
_PROPOSAL_17_SAFE_WRAPPER = {
    Chain.ETHEREUM: "0x48BE9146eBe74Af8f9BbC42A0EB68B484AC8Df31",
    Chain.GNOSIS: "0x3835C338Fe82abEc60DB21dB2f22E251A26D071F",
    Chain.POLYGON: "0x87E6a97bD97D41904B1125A014B16bec50C6A89D",
    Chain.OPTIMISM: "0xe15Eb6549484F7f8F45D0707EA05AA39DBDd65Ce",
    Chain.ARBITRUM_ONE: "0xeED0000fE94d7cfeF4Dc0CA86a223f0F603A61B8",
    Chain.BASE: "0x25c980328762a03F70c2649ef4Be691b811B690A",
    Chain.CELO: "0xaaFBeef195BDAb1Bb6f3Dc9cEbA875Cd72499230",
    Chain.MODE: "0x22bE6fDcd3e29851B29b512F714C328A00A96B83",
    Chain.ROBINHOOD: "0x22bE6fDcd3e29851B29b512F714C328A00A96B83",
}


@pytest.mark.parametrize(("chain", "wrapper"), _PROPOSAL_17_SAFE_WRAPPER.items())
def test_safe_creation_wrapper_is_proposal_17_multisig(
    chain: Chain, wrapper: str
) -> None:
    """CONTRACTS carries the GnosisSafeMultisig from open-autonomy's CHAIN_PROFILES."""
    assert CONTRACTS[chain]["gnosis_safe_proxy_factory"] == wrapper


@pytest.mark.parametrize("chain", [Chain.ETHEREUM, Chain.CELO, Chain.ARBITRUM_ONE])
def test_no_staking_deploy_prerequisites_exist(chain: Chain) -> None:
    """Every ledger entry a no-staking deploy reads exists on Connect's new chains."""
    assert {
        "service_registry",
        "service_registry_token_utility",
        "gnosis_safe_proxy_factory",
        "gnosis_safe_same_address_multisig",
        "safe_multisig_with_recovery_module",
        "recovery_module",
        "multisend",
    } <= set(CONTRACTS[chain])
    assert DEFAULT_RPCS[chain]
    assert DEFAULT_NEW_SAFE_FUNDS[chain][ZERO_ADDRESS] > 0
    assert DEFAULT_EOA_TOPUPS[chain][ZERO_ADDRESS] > 0
    assert chain in WRAPPED_NATIVE_ASSET
    assert chain in DUST
    assert chain in EXPLORER_URL


class TestNativeErc20Face:
    """CELO's ERC-20 face is native CELO, not a wrapped token."""

    def test_only_celo_face_is_a_native_erc20_face(self) -> None:
        """Only Celo's wrapped-native address is the native token itself."""
        assert is_native_erc20_face(Chain.CELO, WRAPPED_NATIVE_ASSET[Chain.CELO])
        assert not is_native_erc20_face(Chain.CELO, USDC[Chain.CELO])
        assert not is_native_erc20_face(
            Chain.ARBITRUM_ONE, WRAPPED_NATIVE_ASSET[Chain.ARBITRUM_ONE]
        )

    def test_face_check_ignores_address_case(self) -> None:
        """A lowercase or checksummed spelling is the same face."""
        face = WRAPPED_NATIVE_ASSET[Chain.CELO]
        assert is_native_erc20_face(Chain.CELO, face.lower())
        assert is_native_erc20_face(Chain.CELO, face.upper().replace("0X", "0x"))

    def test_known_erc20s_exclude_only_the_face(self) -> None:
        """Celo's ERC-20 list drops the face and keeps USDC; other chains keep WETH."""
        celo = erc20_tokens_excluding_native_face(Chain.CELO)
        assert WRAPPED_NATIVE_ASSET[Chain.CELO] not in celo
        assert USDC[Chain.CELO] in celo
        assert WRAPPED_NATIVE_ASSET[Chain.ARBITRUM_ONE] in (
            erc20_tokens_excluding_native_face(Chain.ARBITRUM_ONE)
        )

    def test_celo_face_is_named_as_native(self) -> None:
        """The face is labelled CELO, not WCELO; a real wrapped token keeps its W."""
        assert get_asset_name(Chain.CELO, WRAPPED_NATIVE_ASSET[Chain.CELO]) == "CELO"
        assert (
            get_asset_name(Chain.ARBITRUM_ONE, WRAPPED_NATIVE_ASSET[Chain.ARBITRUM_ONE])
            == "WETH"
        )
