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
"""What each staking contract in `STAKING` asks for, and the mech its agents use."""

import typing as t

from operate.exceptions import ReplyRefusedError
from operate.ledger.profiles import CONTRACTS, DEFAULT_PRIORITY_MECH, OLAS, STAKING
from operate.operate_types import Chain
from operate.utils import same_address


class MechChoice(t.NamedTuple):
    """The mech an agent requests from."""

    marketplace: t.Optional[str]  # None: the agent uses the mech directly
    mech: str
    service_id: int


class StakingTerms(t.NamedTuple):
    """What a staking contract asks for."""

    staking_token: str
    min_staking_deposit: int
    additional_staking_tokens: t.Dict[str, int]
    mech: MechChoice
    agent_ids: t.Tuple[int, ...]  # empty: it accepts any agent


def marketplace_mech(marketplace: str) -> MechChoice:
    """The mech Pearl uses on a marketplace; KeyError if Pearl doesn't know it."""
    mech, service_id = DEFAULT_PRIORITY_MECH[marketplace]
    return MechChoice(marketplace=marketplace, mech=mech, service_id=service_id)


#: The mech used where a staking contract names no marketplace, or none that Pearl knows.
DIRECT_MECH = MechChoice(
    marketplace=None, mech="0x77af31De935740567Cf4fF1986D04B2c964A786a", service_id=0
)
_GNOSIS_MARKETPLACE = marketplace_mech("0x735FAAb1c4Ec41128c367AFb5c3baC73509f70bB")
_GNOSIS_LEGACY_MARKETPLACE = marketplace_mech(
    "0x4554fE75c1f5576c1d7F765B2A036c199Adae329"
)
_BASE_MARKETPLACE = marketplace_mech("0xf24eE42edA0fc9b33B7D41B06Ee8ccD2Ef7C5020")
_OPTIMISM_MARKETPLACE = marketplace_mech("0x46C0D07F55d4F9B5Eed2Fc9680B5953e5fd7b461")
_POLYGON_MARKETPLACE = marketplace_mech("0x343F2B005cF6D70bA610CD9F1F1927049414B582")
_ROBINHOOD_MARKETPLACE = marketplace_mech("0xa45E64d13A30a51b91ae0eb182e88a40e9b18eD8")

#: (stake in OLAS, mech, agent IDs) by staking program; fixed when its contract is created.
_PROGRAMS: t.Dict[Chain, t.Dict[str, t.Tuple[int, MechChoice, t.Tuple[int, ...]]]] = {
    Chain.BASE: {
        "meme_base_alpha_2": (50, DIRECT_MECH, (43,)),
        "meme_base_beta": (50, DIRECT_MECH, (43,)),
        "meme_base_beta_2": (500, DIRECT_MECH, (43,)),
        "meme_base_beta_3": (2500, DIRECT_MECH, (43,)),
        "marketplace_supply_alpha": (5000, _BASE_MARKETPLACE, ()),
        "marketplace_demand_alpha_1": (50, _BASE_MARKETPLACE, ()),
        "marketplace_demand_alpha_2": (500, _BASE_MARKETPLACE, ()),
        "agents_fun_1": (50, _BASE_MARKETPLACE, (43,)),
        "agents_fun_2": (500, _BASE_MARKETPLACE, (43,)),
        "agents_fun_3": (2500, _BASE_MARKETPLACE, (43,)),
        "pett_ai_agent_1": (10, DIRECT_MECH, (80,)),
        "pett_ai_agent_2": (20, DIRECT_MECH, (80,)),
        "pett_ai_agent_3": (10, DIRECT_MECH, (80,)),
        "pett_ai_agent_4": (20, DIRECT_MECH, (80,)),
        "basius_i": (50, _BASE_MARKETPLACE, (115,)),
        "basius_ii": (500, _BASE_MARKETPLACE, (115,)),
        "basius_iii": (2500, _BASE_MARKETPLACE, (115,)),
        "basius_iv": (50, _BASE_MARKETPLACE, (115,)),
        "basius_v": (500, _BASE_MARKETPLACE, (115,)),
        "basius_vi": (2500, _BASE_MARKETPLACE, (115,)),
    },
    Chain.CELO: {
        "meme_celo_alpha_2": (50, DIRECT_MECH, (43,)),
    },
    Chain.GNOSIS: {
        "pearl_alpha": (10, DIRECT_MECH, (14,)),
        "pearl_beta": (20, DIRECT_MECH, (25,)),
        "pearl_beta_2": (50, DIRECT_MECH, (25,)),
        "pearl_beta_3": (50, DIRECT_MECH, (25,)),
        "pearl_beta_4": (50, DIRECT_MECH, (25,)),
        "pearl_beta_5": (5, DIRECT_MECH, (25,)),
        "pearl_beta_6": (2500, _GNOSIS_LEGACY_MARKETPLACE, (25,)),
        "pearl_beta_mech_marketplace": (20, _GNOSIS_LEGACY_MARKETPLACE, (25,)),
        "quickstart_beta_hobbyist": (50, DIRECT_MECH, (25,)),
        "quickstart_beta_hobbyist_2": (250, DIRECT_MECH, (25,)),
        "quickstart_beta_expert": (500, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_2": (500, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_3": (1000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_4": (5000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_5": (5000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_6": (500, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_7": (5000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_8": (1000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_9": (5000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_10": (5000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_11": (5000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_12": (5000, DIRECT_MECH, (25,)),
        "quickstart_beta_expert_15_mech_marketplace": (
            5000,
            _GNOSIS_LEGACY_MARKETPLACE,
            (25,),
        ),
        "quickstart_beta_expert_16_mech_marketplace": (
            5000,
            _GNOSIS_LEGACY_MARKETPLACE,
            (25,),
        ),
        "quickstart_beta_expert_17_mech_marketplace": (
            5000,
            _GNOSIS_LEGACY_MARKETPLACE,
            (25,),
        ),
        "quickstart_beta_expert_18_mech_marketplace": (
            5000,
            _GNOSIS_LEGACY_MARKETPLACE,
            (25,),
        ),
        "pearl_beta_mech_marketplace_1": (2500, _GNOSIS_MARKETPLACE, (25,)),
        "pearl_beta_mech_marketplace_2": (2500, _GNOSIS_MARKETPLACE, (25,)),
        "pearl_beta_mech_marketplace_3": (20, _GNOSIS_MARKETPLACE, (25,)),
        "pearl_beta_mech_marketplace_4": (50, _GNOSIS_MARKETPLACE, (25,)),
        "pearl_beta_mech_marketplace_5": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "pearl_beta_mech_marketplace_6": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "pearl_beta_mech_marketplace_7": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "pearl_beta_mech_marketplace_8": (2500, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_1": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_2": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_3": (500, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_4": (1000, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_5": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_6": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_7": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_8": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_9": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "quickstart_beta_mech_marketplace_expert_10": (
            5000,
            _GNOSIS_MARKETPLACE,
            (25,),
        ),
        "quickstart_beta_mech_marketplace_expert_11": (
            5000,
            _GNOSIS_MARKETPLACE,
            (25,),
        ),
        "quickstart_beta_mech_marketplace_expert_12": (
            5000,
            _GNOSIS_MARKETPLACE,
            (25,),
        ),
        "quickstart_beta_mech_marketplace_expert_13": (
            5000,
            _GNOSIS_MARKETPLACE,
            (25,),
        ),
        "mech_marketplace": (50, _GNOSIS_LEGACY_MARKETPLACE, ()),
        "marketplace_supply_alpha": (5000, _GNOSIS_MARKETPLACE, ()),
        "marketplace_demand_alpha_1": (50, _GNOSIS_MARKETPLACE, ()),
        "marketplace_demand_alpha_2": (500, _GNOSIS_MARKETPLACE, ()),
        "omenstrat_i": (2500, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_ii": (2500, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_iii": (20, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_iv": (50, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_v": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_vi": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_vii": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_viii": (50, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_ix": (2500, _GNOSIS_MARKETPLACE, (25,)),
        "omenstrat_x": (5000, _GNOSIS_MARKETPLACE, (25,)),
        "connect_i": (2500, _GNOSIS_MARKETPLACE, (116,)),
        "connect_ii": (5000, _GNOSIS_MARKETPLACE, (116,)),
    },
    Chain.MODE: {
        "optimus_alpha": (20, DIRECT_MECH, (40,)),
        "modius_alpha": (20, DIRECT_MECH, (40,)),
        "modius_alpha_2": (50, DIRECT_MECH, (40,)),
        "modius_alpha_3": (500, DIRECT_MECH, (40,)),
        "modius_alpha_4": (2500, DIRECT_MECH, (40,)),
    },
    Chain.OPTIMISM: {
        "optimus_alpha_1": (20, DIRECT_MECH, ()),
        "optimus_alpha_2": (50, DIRECT_MECH, (40,)),
        "optimus_alpha_3": (500, DIRECT_MECH, (40,)),
        "optimus_alpha_4": (2500, DIRECT_MECH, (40,)),
        "optimus_i": (50, _OPTIMISM_MARKETPLACE, (40,)),
        "optimus_ii": (500, _OPTIMISM_MARKETPLACE, (40,)),
        "optimus_iii": (2500, _OPTIMISM_MARKETPLACE, (40,)),
        "optimus_iv": (50, _OPTIMISM_MARKETPLACE, (40,)),
        "optimus_v": (500, _OPTIMISM_MARKETPLACE, (40,)),
        "optimus_vi": (2500, _OPTIMISM_MARKETPLACE, (40,)),
    },
    Chain.POLYGON: {
        "polygon_beta_1": (50, _POLYGON_MARKETPLACE, (86,)),
        "polygon_beta_2": (500, _POLYGON_MARKETPLACE, (86,)),
        "polygon_beta_3": (5000, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_i": (50, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_ii": (500, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_iii": (5000, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_iv": (50, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_v": (500, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_vi": (5000, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_vii": (50, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_viii": (500, _POLYGON_MARKETPLACE, (86,)),
        "polystrat_ix": (5000, _POLYGON_MARKETPLACE, (86,)),
    },
    Chain.ROBINHOOD: {
        "connect_i": (50, _ROBINHOOD_MARKETPLACE, (116,)),
        "connect_ii": (2500, _ROBINHOOD_MARKETPLACE, (116,)),
        "connect_iii": (5000, _ROBINHOOD_MARKETPLACE, (116,)),
    },
}

#: By staking contract address.
STAKING_TERMS: t.Dict[Chain, t.Dict[str, StakingTerms]] = {
    chain: {
        STAKING[chain][program_id]: StakingTerms(
            staking_token=OLAS[chain],
            min_staking_deposit=stake * 10**18,
            additional_staking_tokens={},
            mech=mech,
            agent_ids=agent_ids,
        )
        for program_id, (stake, mech, agent_ids) in programs.items()
    }
    for chain, programs in _PROGRAMS.items()
}


def get_staking_terms(
    chain: Chain, staking_contract: t.Optional[str]
) -> t.Optional[StakingTerms]:
    """Terms of a staking contract, or None if Pearl doesn't know it."""
    if staking_contract is None:
        return None
    return next(
        (
            terms
            for address, terms in STAKING_TERMS.get(chain, {}).items()
            if same_address(address, staking_contract)
        ),
        None,
    )


def is_known_mech(mech: str) -> bool:
    """Whether Pearl uses this mech, directly or through a marketplace."""
    known = (DIRECT_MECH.mech, *(mech_ for mech_, _ in DEFAULT_PRIORITY_MECH.values()))
    return any(same_address(mech, mech_) for mech_ in known)


def _comparable(value: t.Any) -> t.Any:
    """`value` with its addresses in lower case, and a list as a tuple."""
    if isinstance(value, (list, tuple)):
        return tuple(value)
    if isinstance(value, dict):
        return {_comparable(key): item for key, item in value.items()}
    return value.lower() if isinstance(value, str) else value


def check_staking_params(
    chain: Chain, staking_contract: str, params: t.Dict, allow_custom: bool
) -> None:
    """Refuse the params an RPC names for a staking contract if they aren't as expected."""
    terms = get_staking_terms(chain, staking_contract)
    if terms is None and not allow_custom:
        raise ReplyRefusedError(
            f"Staking contract {staking_contract} on {chain.value} isn't in the table."
        )
    expected: t.Dict[str, t.Any] = {
        name: CONTRACTS[chain][name]
        for name in ("service_registry", "service_registry_token_utility")
    }
    if terms is not None:
        expected["staking_token"] = terms.staking_token
        expected["min_staking_deposit"] = terms.min_staking_deposit
        expected["additional_staking_tokens"] = terms.additional_staking_tokens
        expected["agent_ids"] = terms.agent_ids
    for name, value in expected.items():
        if _comparable(params[name]) != _comparable(value):
            raise ReplyRefusedError(
                f"{name} of staking contract {staking_contract} on {chain.value} is "
                f"reported as {params[name]}, not {value}."
            )
