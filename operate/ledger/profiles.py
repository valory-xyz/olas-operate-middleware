# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2023 Valory AG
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

"""
Chain profiles.

Helper classes for ledger interactions.
"""

import typing as t
from functools import cache

from autonomy.chain.base import registry_contracts
from autonomy.chain.constants import CHAIN_PROFILES, DEFAULT_MULTISEND

from operate.constants import NO_STAKING_PROGRAM_ID, ZERO_ADDRESS
from operate.ledger import (
    CHAINS,
    NATIVE_CURRENCY_DECIMALS,
    get_currency_denom,
    get_default_ledger_api,
)
from operate.operate_types import Chain, ContractAddresses, to_checksum_if_address
from operate.serialization import BigInt

# TODO: Refactor, remove the usage of CONTRACTS and use CHAIN_PROFILES from Open Autonomy instead.
CONTRACTS: t.Dict[Chain, ContractAddresses] = {}
for _chain in CHAINS:
    if _chain.value in CHAIN_PROFILES:
        profile = CHAIN_PROFILES[_chain.value]
        contracts_dict = {
            "service_registry": profile["service_registry"],
            "service_registry_token_utility": profile["service_registry_token_utility"],
            "gnosis_safe_proxy_factory": profile["gnosis_safe_proxy_factory"],
            "gnosis_safe_same_address_multisig": profile[
                "gnosis_safe_same_address_multisig"
            ],
            "safe_multisig_with_recovery_module": profile[
                "safe_multisig_with_recovery_module"
            ],
            "recovery_module": profile["recovery_module"],
            "multisend": DEFAULT_MULTISEND,
        }
        # Add optional ERC8004 contracts if available
        if "erc8004_identity_registry" in profile:
            contracts_dict["erc8004_identity_registry"] = profile[
                "erc8004_identity_registry"
            ]
        if "erc8004_identity_registry_bridger" in profile:
            contracts_dict["erc8004_identity_registry_bridger"] = profile[
                "erc8004_identity_registry_bridger"
            ]
        if "sign_message_lib" in profile:
            contracts_dict["sign_message_lib"] = profile["sign_message_lib"]
        CONTRACTS[_chain] = ContractAddresses(contracts_dict)

#: Curated staking programs, mapping ``staking_program_id`` -> staking
#: contract address, per chain.
#:
#: ``staking_program_id`` is a **frozen, public identifier**: it is hardcoded
#: in the frontend and persisted in users' local service configs. Once an id
#: has shipped it must never change, or it would orphan every service that
#: references it. Therefore existing ids below are kept as-is even where they
#: violate the convention (these are grandfathered in the test allowlist).
#:
#: Convention for ids of **newly added** contracts:
#:   1. Default to ``lower_snake_case(metadataHash()["name"])`` -- the slug of
#:      the contract's on-chain metadata name. The slug lowercases the name and
#:      replaces every run of non-alphanumeric characters with a single ``_``.
#:   2. Ids must be unique per chain. If the slug collides with an existing id
#:      (on-chain names are not unique), disambiguate with a numeric suffix.
#:   3. If the contract joins an existing numbered family whose ids predate this
#:      convention (e.g. ``optimus_alpha_*``), match that family's suffix style
#:      instead of the raw slug so the series stays readable.
#:   4. The chosen id must be agreed with the frontend in the same release,
#:      since both repos hardcode it.
#:
#: ``test_ledger_profiles`` enforces (1) the lower_snake_case format offline and
#: (2) the slug-matches-on-chain-name rule as an integration test.
STAKING: t.Dict[Chain, t.Dict[str, str]] = {
    Chain.ARBITRUM_ONE: {},
    Chain.GNOSIS: {
        "pearl_alpha": "0xEE9F19b5DF06c7E8Bfc7B28745dcf944C504198A",
        "pearl_beta": "0xeF44Fb0842DDeF59D37f85D61A1eF492bbA6135d",
        "pearl_beta_2": "0x1c2F82413666d2a3fD8bC337b0268e62dDF67434",
        "pearl_beta_3": "0xBd59Ff0522aA773cB6074ce83cD1e4a05A457bc1",
        "pearl_beta_4": "0x3052451e1eAee78e62E169AfdF6288F8791F2918",
        "pearl_beta_5": "0x4Abe376Fda28c2F43b84884E5f822eA775DeA9F4",
        "pearl_beta_6": "0x6C6D01e8eA8f806eF0c22F0ef7ed81D868C1aB39",
        "pearl_beta_mech_marketplace": "0xDaF34eC46298b53a3d24CBCb431E84eBd23927dA",
        "quickstart_beta_hobbyist": "0x389B46c259631Acd6a69Bde8B6cEe218230bAE8C",
        "quickstart_beta_hobbyist_2": "0x238EB6993b90a978ec6AAD7530d6429c949C08DA",
        "quickstart_beta_expert": "0x5344B7DD311e5d3DdDd46A4f71481bD7b05AAA3e",
        "quickstart_beta_expert_2": "0xb964e44c126410df341ae04B13aB10A985fE3513",
        "quickstart_beta_expert_3": "0x80faD33Cadb5F53f9D29F02Db97D682E8b101618",
        "quickstart_beta_expert_4": "0xaD9d891134443B443D7F30013c7e14Fe27F2E029",
        "quickstart_beta_expert_5": "0xE56dF1E563De1B10715cB313D514af350D207212",
        "quickstart_beta_expert_6": "0x2546214aEE7eEa4bEE7689C81231017CA231Dc93",
        "quickstart_beta_expert_7": "0xD7A3C8b975f71030135f1a66e9e23164d54fF455",
        "quickstart_beta_expert_8": "0x356C108D49C5eebd21c84c04E9162de41933030c",
        "quickstart_beta_expert_9": "0x17dBAe44BC5618Cc254055b386A29576b4F87015",
        "quickstart_beta_expert_10": "0xB0ef657b8302bd2c74B6E6D9B2b4b39145b19c6f",
        "quickstart_beta_expert_11": "0x3112c1613eAC3dBAE3D4E38CeF023eb9E2C91CF7",
        "quickstart_beta_expert_12": "0xF4a75F476801B3fBB2e7093aCDcc3576593Cc1fc",
        "quickstart_beta_expert_15_mech_marketplace": "0x88eB38FF79fBa8C19943C0e5Acfa67D5876AdCC1",
        "quickstart_beta_expert_16_mech_marketplace": "0x6c65430515c70a3f5E62107CC301685B7D46f991",
        "quickstart_beta_expert_17_mech_marketplace": "0x1430107A785C3A36a0C1FC0ee09B9631e2E72aFf",
        "quickstart_beta_expert_18_mech_marketplace": "0x041e679d04Fc0D4f75Eb937Dea729Df09a58e454",
        "pearl_beta_mech_marketplace_1": "0xAb10188207Ea030555f53C8A84339A92f473aa5e",
        "pearl_beta_mech_marketplace_2": "0x8d7bE092d154b01d404f1aCCFA22Cef98C613B5D",
        "pearl_beta_mech_marketplace_3": "0x9D00A0551F20979080d3762005C9B74D7Aa77b85",
        "pearl_beta_mech_marketplace_4": "0xE2f80659dB1069f3B6a08af1A62064190c119543",
        "pearl_beta_mech_marketplace_5": "0x536D04dBD9A2310152a0D2d8D18daDFCA8Bb26b0",
        "pearl_beta_mech_marketplace_6": "0xac3Ed39D18d9C951BD2e7F0024114849C0a25295",
        "pearl_beta_mech_marketplace_7": "0xB2303F9913f11131A74F4b05099Ced2043cc72C4",
        "pearl_beta_mech_marketplace_8": "0x12bdd401Ac300482f4017C64c6c930ee40424c08",
        "quickstart_beta_mech_marketplace_expert_1": "0xdB9E2713c3dA3C403F2eA6E570eB978b00304e9E",
        "quickstart_beta_mech_marketplace_expert_2": "0x1E90522b45c771DCF5f79645B9e96551d2ECaF62",
        "quickstart_beta_mech_marketplace_expert_3": "0x75EECA6207be98cAc3fDE8a20eCd7B01e50b3472",
        "quickstart_beta_mech_marketplace_expert_4": "0x9c7F6103e3a72E4d1805b9C683Ea5B370Ec1a99f",
        "quickstart_beta_mech_marketplace_expert_5": "0xcdC603e0Ee55Aae92519f9770f214b2Be4967f7d",
        "quickstart_beta_mech_marketplace_expert_6": "0x22D6cd3d587D8391C3aAE83a783f26c67ab54A85",
        "quickstart_beta_mech_marketplace_expert_7": "0xaaEcdf4d0CBd6Ca0622892Ac6044472f3912A5f3",
        "quickstart_beta_mech_marketplace_expert_8": "0x168aED532a0CD8868c22Fc77937Af78b363652B1",
        "quickstart_beta_mech_marketplace_expert_9": "0xdDa9cD214F12e7C2D58E871404A0A3B1177065C8",
        "quickstart_beta_mech_marketplace_expert_10": "0x53a38655B4e659eF4C7F88A26fbF5c67932C7156",
        "quickstart_beta_mech_marketplace_expert_11": "0x1eaDe40561C61fa7AcC5D816b1FC55a8d9B58519",
        "quickstart_beta_mech_marketplace_expert_12": "0x99Fe6B5C9980Fc3A44b1Dc32A76Db6aDfcf4c75e",
        "quickstart_beta_mech_marketplace_expert_13": "0x1F81cF353051dAA8919d1777c58b667025794dDc",
        "mech_marketplace": "0x998dEFafD094817EF329f6dc79c703f1CF18bC90",
        "marketplace_supply_alpha": "0xCAbD0C941E54147D40644CF7DA7e36d70DF46f44",
        "marketplace_demand_alpha_1": "0x9d6e7aB0B5B48aE5c146936147C639fEf4575231",
        "marketplace_demand_alpha_2": "0x9fb17E549FefcCA630dd92Ea143703CeE4Ea4340",
        "omenstrat_i": "0x1E215da0541B4a77a66e21F17413A877B84Ab129",
        "omenstrat_ii": "0xC2BbfC0d2F5a341DcdCc9f3B78FAF7B04f0244ff",
        "omenstrat_iii": "0xABD4f159a088E7f18FEE8241cF9367f1d746780f",
        "omenstrat_iv": "0xc9940B9dACA9FDf1B0cD6dE8e3D25ddDC8C9fd0D",
        "omenstrat_v": "0x93aAA7155942700cad74c250263fB2D0c6F72B27",
        "omenstrat_vi": "0xB7ab6F7e6993Df1f0c6A9B177B169Faf4b0C9CCa",
        "omenstrat_vii": "0xB801FD1728Eef27418FE03720b1FF3E769F35152",
        "omenstrat_viii": "0x9C254A169D71cFF6766D9702425Ec467B62B95EC",
        "omenstrat_ix": "0x36CB5b4e6befc5Cc3f6801Cc290C3d9148f6D7Cf",
        "omenstrat_x": "0xd467492f65FCA11786982b9743ed4E1F79cE81A1",
        "connect_i": "0xe09B0b884A0d483f52BE854CdaaA59e0150bF9c2",
        "connect_ii": "0xC6860D6127fa605403f1567513D9c6ebfB8A278A",
    },
    Chain.OPTIMISM: {
        "optimus_alpha_1": "0x88996bbdE7f982D93214881756840cE2c77C4992",
        "optimus_alpha_2": "0xBCA056952D2A7a8dD4A002079219807CFDF9fd29",
        "optimus_alpha_3": "0x0f69f35652B1acdbD769049334f1AC580927E139",
        "optimus_alpha_4": "0x6891Cf116f9a3bDbD1e89413118eF81F69D298C3",
        "optimus_i": "0xCDA7deEf16f6b1BfC1bB5C89B7E4FAa91D9ebF7b",
        "optimus_ii": "0x746281b8fbDbd008729Dc9382392810F771B1BfD",
        "optimus_iii": "0x5a4317A5695aD6E86744eFC824414cF899f07C68",
        "optimus_iv": "0xaDa8AFB446576483B791f58Da33b20ebd217c1fE",
        "optimus_v": "0x767F4101183Ca56325270facbF0FcdDFEfd043aA",
        "optimus_vi": "0x307a23a821f7B837308cfd7673650674B5780b36",
    },
    Chain.ETHEREUM: {},
    Chain.BASE: {
        "meme_base_alpha_2": "0xc653622FD75026a020995a1d8c8651316cBBc4dA",
        "meme_base_beta": "0x6011E09e7c095e76980b22498d69dF18EB62BeD8",
        "meme_base_beta_2": "0xfb7669c3AdF673b3A545Fa5acd987dbfdA805e22",
        "meme_base_beta_3": "0xCA61633b03c54F64b6A7F1f9A9C0A6Feb231Cc4D",
        "marketplace_supply_alpha": "0xB14Cd66c6c601230EA79fa7Cc072E5E0C2F3A756",
        "marketplace_demand_alpha_1": "0x38Eb3838Dab06932E7E1E965c6F922aDfE494b88",
        "marketplace_demand_alpha_2": "0xBE6E12364B549622395999dB0dB53f163994D7AF",
        "agents_fun_1": "0x2585e63df7BD9De8e058884D496658a030b5c6ce",
        "agents_fun_2": "0x26FA75ef9Ccaa60E58260226A71e9d07564C01bF",
        "agents_fun_3": "0x4D4233EBF0473Ca8f34d105A6256A2389176F0Ce",
        "pett_ai_agent_1": "0x31183503be52391844594b4B587F0e764eB3956E",
        "pett_ai_agent_2": "0xEA15F76D7316B09b3f89613e32d3B780619d61e2",
        "pett_ai_agent_3": "0xFA0ca3935758cB81D35A8F1395b9Eb5a596ce301",
        "pett_ai_agent_4": "0x00D544c10BDC0E9b0a71CeAF52C1342BB8f21c1D",
        "basius_i": "0x0fB55CEf7B12B76ea52900325461a5443F51B43F",
        "basius_ii": "0x728ca3b024Ba4c273695Df6e45e79DB675B8c756",
        "basius_iii": "0x9593C4524DF86f46935aa0eC996B4ccBe71c8234",
        "basius_iv": "0x180E4A9A59BA5B6817fA0668A864343147E8A63b",
        "basius_v": "0xad7f7DE6909f1DE49c14F4003d37485A02012159",
        "basius_vi": "0x3639E1C2F9a7FF11aAdD239Cd778A7b5af39820b",
    },
    Chain.CELO: {
        "meme_celo_alpha_2": "0x95D12D193d466237Bc1E92a1a7756e4264f574AB",
    },
    Chain.MODE: {
        "optimus_alpha": "0x5fc25f50E96857373C64dC0eDb1AbCBEd4587e91",
        "modius_alpha": "0x534C0A05B6d4d28d5f3630D6D74857B253cf8332",
        "modius_alpha_2": "0xeC013E68FE4B5734643499887941eC197fd757D0",
        "modius_alpha_3": "0x9034D0413D122015710f1744A19eFb1d7c2CEB13",
        "modius_alpha_4": "0x8BcAdb2c291C159F9385964e5eD95a9887302862",
    },
    Chain.POLYGON: {
        "polygon_beta_1": "0x9F1936f6afB5EAaA2220032Cf5e265F2Cc9511Cc",
        "polygon_beta_2": "0x22D58680F643333F93205B956a4Aa1dC203a16Ad",
        "polygon_beta_3": "0x8887C2852986e7cbaC99B6065fFe53074A6BCC26",  # Note: “Polygon Alpha 3” is a typo in apps — the correct name is Polygon Beta 3.
        "polystrat_i": "0x35C9C87a8caD9B7fd9d367Eb4Fd287365688E000",
        "polystrat_ii": "0xD7F69649691039E86F15153c7BD567aA0049d122",
        "polystrat_iii": "0x7dbF10769CA7528ec9aA440b668C716Caf08e7EA",
        "polystrat_iv": "0xb7D3Bad3a08889838096b4B583fA6785c614d0a5",
        "polystrat_v": "0x4c367f1Df1e16263d55A896c0909cCa7333D835F",
        "polystrat_vi": "0xf7F371f2E72E326d42323562a14ED01fF5a53D12",
        "polystrat_vii": "0x1eFb70d9e7ec63F7CC51BF684E3e4AF54eF3CE46",
        "polystrat_viii": "0x003685C1F4B978e4D975D2457f707e8d6Eedc62E",
        "polystrat_ix": "0x1674997dA73Bfb3116aC251fF9E1dB2905D18223",
    },
    Chain.ROBINHOOD: {
        "connect_i": "0x228DC61b838D6eD82347a93aA2cd3e28544808Ea",
        "connect_ii": "0x009Cda4D71c56Db6A1bac850483DB8E01D32884E",
        "connect_iii": "0x7Bb72fa48b274672Cb6A362045cdCf470aEe99b2",
    },
}


#: Programs Pearl no longer stakes on; see docs/staking-and-onchain-model.md#retired-staking-programs.
RETIRED_STAKING_PROGRAMS: t.Dict[Chain, t.FrozenSet[str]] = {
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


# Mirrors the frontend's `frontend/config/activityCheckers.ts`. A new decoupled
# program batch must be added here, to STAKING, and to _DECOUPLED_PROGRAMS in
# tests/test_ledger_profiles.py together; miss this table and the agent silently
# stays on the on-chain path.
DECOUPLED_ACTIVITY_CHECKERS: t.Dict[Chain, str] = {
    Chain.GNOSIS: "0x3514EeA47C03dF8d9FdD68A469908755d2870c48",
    Chain.BASE: "0xE73C4e90983aa65d42b2de968E0C8F25Ced835A8",
    Chain.OPTIMISM: "0x408dCA2b565f5eC7779C181870feFb51Ed67C3F4",
    Chain.POLYGON: "0x5B70A66fe68c4c86FFd724B58cc56049c70e9D3D",
    Chain.ROBINHOOD: "0x8d790f3ac75fD9c0F7fdB84fd09FE8CF7D0dBB6B",
}


DEFAULT_PRIORITY_MECH = {  # maps mech marketplace address to its default priority mech address and service id
    "0x4554fE75c1f5576c1d7F765B2A036c199Adae329": (
        "0x552cEA7Bc33CbBEb9f1D90c1D11D2C6daefFd053",
        975,
    ),
    "0x735FAAb1c4Ec41128c367AFb5c3baC73509f70bB": (
        "0xC05e7412439bD7e91730a6880E18d5D5873F632C",
        2182,
    ),
    "0xf24eE42edA0fc9b33B7D41B06Ee8ccD2Ef7C5020": (
        "0xD091721fCB81dA1871F5903BC6AC446Dc6e0BBd6",
        609,
    ),
    "0x343F2B005cF6D70bA610CD9F1F1927049414B582": (
        "0x45F25db135E83d7a010b05FFc1202F8473E3ae7D",
        25,
    ),
    "0x46C0D07F55d4F9B5Eed2Fc9680B5953e5fd7b461": (
        "0x650C77F49cFa69e2AC1990A6B4585C322B012D0d",
        194,
    ),
    "0xa45E64d13A30a51b91ae0eb182e88a40e9b18eD8": (
        "0x7aB7034285FB57610053125c9E71f9F3738eB1F7",
        3,
    ),
}


#: Service manager of each chain. A change on-chain needs a Pearl release.
SERVICE_MANAGERS: t.Dict[Chain, str] = {
    Chain.ARBITRUM_ONE: "0xD421f433e36465B3e558B1121F584ac09Fc33DF8",
    Chain.BASE: "0x1262136cac6a06A782DC94eb3a3dF0b4d09FF6A6",
    Chain.CELO: "0x84B4DA67B37B1EA1dea9c7044042C1d2297b80a0",
    Chain.ETHEREUM: "0x94a1892D91c05D0C61c3f49F42205D2285b914c9",
    Chain.GNOSIS: "0x068a4f0946cF8c7f9C1B58a3b5243Ac8843bf473",
    Chain.MODE: "0xcDdD9D9ABaB36fFa882530D69c73FeE5D4001C2d",
    Chain.OPTIMISM: "0xA5C7FbCCFf28441b7d250412b0Fb87AA1c8b14AD",
    Chain.POLYGON: "0xE3e5Df46060370af5Fd37B2aA11e7dac3cCB4bd0",
    Chain.ROBINHOOD: "0x63e66d7ad413C01A7b49C7FF4e3Bb765C4E4bd1b",
}

#: Pinned because some default RPCs aren't archive nodes, so `eth_getCode` can't find them.
SERVICE_REGISTRY_START_BLOCKS: t.Dict[Chain, int] = {
    Chain.ARBITRUM_ONE: 174_008_819,
    Chain.CELO: 24_205_712,
    Chain.ETHEREUM: 15_178_299,
    Chain.GNOSIS: 27_871_084,
    Chain.POLYGON: 41_783_952,
    Chain.BASE: 10_827_380,
    Chain.MODE: 14_444_011,
    Chain.OPTIMISM: 116_423_039,
    Chain.ROBINHOOD: 58_564_789,
}


class RelayContracts(t.NamedTuple):
    """The Relay contracts Pearl pays or approves, in lower case."""

    depository: str
    swap_contracts: t.FrozenSet[str]
    spenders: t.FrozenSet[str]


_RELAY_DEPOSITORY = "0x4cd00e387622c35bddb9b4c962c136462338bc31"
_RELAY_ROUTERS = frozenset(
    {
        "0xb92fe925dc43a0ecde6c8b1a2709c170ec4fff4f",  # v3
        "0x0729e2a4716d9f7dd17858d5d504426d228697f7",  # v3.2
    }
)
_RELAY_APPROVAL_PROXIES = frozenset(
    {
        "0xccc88a9d1b4ed6b0eaba998850414b24f1c315be",  # v3
        "0x5567954cd026cebfe486062cb75848e0f1c12e58",  # v3.2
    }
)
#: From https://api.relay.link/chains; the same on every supported chain.
RELAY_CONTRACTS: t.Dict[Chain, RelayContracts] = {
    chain: RelayContracts(
        depository=_RELAY_DEPOSITORY,
        swap_contracts=_RELAY_ROUTERS | _RELAY_APPROVAL_PROXIES,
        spenders=_RELAY_APPROVAL_PROXIES | {_RELAY_DEPOSITORY},
    )
    for chain in SERVICE_MANAGERS
}


# ERC20 token addresses
OLAS: t.Dict[Chain, str] = {
    Chain.ARBITRUM_ONE: "0x064F8B858C2A603e1b106a2039f5446D32dc81c1",
    Chain.BASE: "0x54330d28ca3357F294334BDC454a032e7f353416",
    Chain.CELO: "0xaCFfAe8e57Ec6E394Eb1b41939A8CF7892DbDc51",
    Chain.ETHEREUM: "0x0001A500A6B18995B03f44bb040A5fFc28E45CB0",
    Chain.GNOSIS: "0xcE11e14225575945b8E6Dc0D4F2dD4C570f79d9f",
    Chain.MODE: "0xcfD1D50ce23C46D3Cf6407487B2F8934e96DC8f9",
    Chain.OPTIMISM: "0xFC2E6e6BCbd49ccf3A5f029c79984372DcBFE527",
    Chain.POLYGON: "0xFEF5d947472e72Efbb2E388c730B7428406F2F95",
    Chain.ROBINHOOD: "0x092963938deBD8013a2e545b3549f8A5ec0D2286",
}

#: Tokens that Relay swaps before it bridges them, in lower case.
RELAY_SWAP_FIRST_TOKENS: t.Dict[Chain, t.FrozenSet[str]] = {
    chain: frozenset(
        {OLAS[chain].lower()}
        | ({ZERO_ADDRESS} if chain in (Chain.GNOSIS, Chain.POLYGON) else set())
    )
    for chain in RELAY_CONTRACTS
}

USDC: t.Dict[Chain, str] = {
    Chain.ARBITRUM_ONE: "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
    Chain.BASE: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
    Chain.CELO: "0xcebA9300f2b948710d2653dD7B07f33A8B32118C",
    Chain.ETHEREUM: "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
    Chain.GNOSIS: "0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83",
    Chain.MODE: "0xd988097fb8612cc24eeC14542bC03424c656005f",
    Chain.OPTIMISM: "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85",
    Chain.POLYGON: "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
}

USDC_E: t.Dict[Chain, str] = {
    Chain.GNOSIS: "0x2a22f9c3b484c3629090FeED35F17Ff8F88f76F0",
    Chain.OPTIMISM: "0x7F5c764cBc14f9669B88837ca1490cCa17c31607",
    Chain.POLYGON: "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174",
}

PUSD: t.Dict[Chain, str] = {
    Chain.POLYGON: "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB",
}

USDG: t.Dict[Chain, str] = {
    Chain.ETHEREUM: "0xe343167631d89B6Ffc58B88d6b7fB0228795491D",
    Chain.ROBINHOOD: "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168",
}

WRAPPED_NATIVE_ASSET = {
    Chain.ARBITRUM_ONE: "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
    Chain.BASE: "0x4200000000000000000000000000000000000006",
    Chain.CELO: "0x471EcE3750Da237f93B8E339c536989b8978a438",  # Dual token
    Chain.ETHEREUM: "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
    Chain.GNOSIS: "0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d",
    Chain.MODE: "0x4200000000000000000000000000000000000006",
    Chain.OPTIMISM: "0x4200000000000000000000000000000000000006",
    Chain.POLYGON: "0x0d500B1d8E8eF31E21C99d1Db9A6444d3ADf1270",
    Chain.ROBINHOOD: "0x0Bd7D308f8E1639FAb988df18A8011f41EAcAD73",
}

NATIVE_ERC20_FACE: t.Dict[Chain, str] = {Chain.CELO: WRAPPED_NATIVE_ASSET[Chain.CELO]}


def is_native_erc20_face(chain: Chain, address: str) -> bool:
    """Whether address is the native token's own ERC-20 face on chain."""
    face = NATIVE_ERC20_FACE.get(chain)
    return face is not None and face.lower() == address.lower()


ERC20_TOKENS = {
    "OLAS": OLAS,
    "USDC": USDC,
    "USDC.e": USDC_E,
    "USDG": USDG,
    "WRAPPED_NATIVE": WRAPPED_NATIVE_ASSET,
    "pUSD": PUSD,
}

#: ERC-20 token addresses indexed by chain ID, derived from ERC20_TOKENS.
#: Used by fund_recovery_manager to scan/transfer ERC-20 assets without
#: symbol-based lookups.
ERC20_TOKENS_BY_CHAIN_ID: t.Dict[int, t.List[str]] = {}
for _chain_map in ERC20_TOKENS.values():
    for _chain, _addr in _chain_map.items():
        if hasattr(_chain, "id"):
            ERC20_TOKENS_BY_CHAIN_ID.setdefault(_chain.id, [])
            if _addr not in ERC20_TOKENS_BY_CHAIN_ID[_chain.id]:
                ERC20_TOKENS_BY_CHAIN_ID[_chain.id].append(_addr)


def erc20_tokens_excluding_native_face(chain: Chain) -> t.List[str]:
    """Known ERC-20 addresses on chain, minus the native token's ERC-20 face."""
    return [
        token
        for token in ERC20_TOKENS_BY_CHAIN_ID.get(chain.id, [])
        if not is_native_erc20_face(chain, token)
    ]


DUST = {
    Chain.ARBITRUM_ONE: int(1e14),
    Chain.BASE: int(1e14),
    Chain.CELO: int(1e15),
    Chain.ETHEREUM: int(1e14),
    Chain.GNOSIS: int(1e15),
    Chain.MODE: int(1e14),
    Chain.OPTIMISM: int(1e14),
    Chain.POLYGON: int(1e14),
    Chain.ROBINHOOD: int(1e14),
}

DEFAULT_NEW_SAFE_FUNDS: t.Dict[Chain, t.Dict[str, int]] = {
    Chain.ARBITRUM_ONE: {
        ZERO_ADDRESS: int(1e15 / 4),
    },
    Chain.BASE: {
        ZERO_ADDRESS: int(1e15 / 4),
    },
    Chain.CELO: {
        ZERO_ADDRESS: int(1e18),
    },
    Chain.ETHEREUM: {
        ZERO_ADDRESS: int(1e15 / 4),
    },
    Chain.GNOSIS: {
        ZERO_ADDRESS: int(1e18),
    },
    Chain.MODE: {
        ZERO_ADDRESS: int(1e15 / 4),
    },
    Chain.OPTIMISM: {
        ZERO_ADDRESS: int(1e15 / 4),
    },
    Chain.POLYGON: {
        ZERO_ADDRESS: int(1e18),
    },
    Chain.ROBINHOOD: {
        ZERO_ADDRESS: int(1e15 / 4),
    },
}

DEFAULT_EOA_TOPUPS = {
    Chain.ARBITRUM_ONE: {ZERO_ADDRESS: BigInt(2_500_000_000_000_000)},
    Chain.BASE: {ZERO_ADDRESS: BigInt(2_500_000_000_000_000)},
    Chain.CELO: {ZERO_ADDRESS: BigInt(750_000_000_000_000_000)},
    Chain.ETHEREUM: {ZERO_ADDRESS: BigInt(10_000_000_000_000_000)},
    Chain.GNOSIS: {ZERO_ADDRESS: BigInt(750_000_000_000_000_000)},
    Chain.MODE: {ZERO_ADDRESS: BigInt(250_000_000_000_000)},
    Chain.OPTIMISM: {ZERO_ADDRESS: BigInt(2_500_000_000_000_000)},
    Chain.POLYGON: {ZERO_ADDRESS: BigInt(8_000_000_000_000_000_000)},
    Chain.ROBINHOOD: {ZERO_ADDRESS: BigInt(2_500_000_000_000_000)},
}

DEFAULT_EOA_TOPUPS_WITHOUT_SAFE = {
    chain: {asset: amount * 2 for asset, amount in amounts.items()}
    for chain, amounts in DEFAULT_EOA_TOPUPS.items()
}

DEFAULT_RECOVERY_TOPUPS = {
    Chain.ARBITRUM_ONE: {ZERO_ADDRESS: BigInt(625_000_000_000_000)},
    Chain.BASE: {ZERO_ADDRESS: BigInt(625_000_000_000_000)},
    Chain.CELO: {ZERO_ADDRESS: BigInt(187_500_000_000_000_000)},
    Chain.ETHEREUM: {ZERO_ADDRESS: BigInt(2_500_000_000_000_000)},
    Chain.GNOSIS: {ZERO_ADDRESS: BigInt(187_500_000_000_000_000)},
    Chain.MODE: {ZERO_ADDRESS: BigInt(62_500_000_000_000)},
    Chain.OPTIMISM: {ZERO_ADDRESS: BigInt(625_000_000_000_000)},
    Chain.POLYGON: {ZERO_ADDRESS: BigInt(2_000_000_000_000_000_000)},
    Chain.ROBINHOOD: {ZERO_ADDRESS: BigInt(625_000_000_000_000)},
}

DEFAULT_EOA_THRESHOLD = 0.5

#: Source chain -> tokens a funding run accepts deposits in (v1 matrix).
#: USDC sources are gas-abstracted only where CIRCLE_PAYMASTER has an entry.
FUNDING_SOURCES: t.Dict[Chain, t.List[str]] = {
    Chain.ETHEREUM: [ZERO_ADDRESS, USDC[Chain.ETHEREUM]],
    Chain.BASE: [ZERO_ADDRESS, USDC[Chain.BASE]],
    Chain.OPTIMISM: [ZERO_ADDRESS, USDC[Chain.OPTIMISM]],
    Chain.POLYGON: [ZERO_ADDRESS, USDC[Chain.POLYGON]],
    Chain.ARBITRUM_ONE: [ZERO_ADDRESS, USDC[Chain.ARBITRUM_ONE]],
    Chain.GNOSIS: [ZERO_ADDRESS],
    Chain.ROBINHOOD: [ZERO_ADDRESS],
}

#: Funding-run quote buffer per step kind present, in basis points of the
#: amount asked: it absorbs price movement between the quote the user acts on
#: and the final re-quote. Any unused part is swept to the destination.
FUNDING_RUN_BUFFER_BPS: t.Dict[str, int] = {
    "bridge": 100,
    "swap": 150,
}

#: Destination chain -> tokens a funding run cannot deliver: Relay has no
#: route into them, from any source, and no Balancer pool is configured.
FUNDING_RUN_UNROUTABLE: t.Dict[Chain, t.List[str]] = {
    Chain.MODE: [OLAS[Chain.MODE]],
}

# Contract set for gas-abstracted funding (verified on-chain).
EIP7702_DELEGATE = "0xe6Cae83BdE06E4c305530e199D7217f42808555B"  # Simple7702Account
ERC4337_ENTRYPOINT = "0x4337084D9E255Ff0702461CF8895CE9E3b5Ff108"  # v0.8
_CIRCLE_PAYMASTER_V08 = "0x0578cFB241215b77442a541325d6A4E6dFE700Ec"
#: Chains where Circle Paymaster v0.8 is deployed. Absence of a chain here is
#: the single switch that keeps a USDC source from being gas-abstracted.
CIRCLE_PAYMASTER: t.Dict[Chain, str] = {
    Chain.ETHEREUM: _CIRCLE_PAYMASTER_V08,
    Chain.BASE: _CIRCLE_PAYMASTER_V08,
    Chain.OPTIMISM: _CIRCLE_PAYMASTER_V08,
    Chain.POLYGON: _CIRCLE_PAYMASTER_V08,
    Chain.ARBITRUM_ONE: _CIRCLE_PAYMASTER_V08,
}
BUNDLER_URL_TEMPLATE = "https://api.candide.dev/public/v3/{chain_id}"
#: Floor of the USDC the paymaster may pre-charge per operation, in base units;
#: `GasAbstractedSender.usdc_gas_cap` sizes the actual cap from live fees.
GAS_ABSTRACTION_USDC_CAP: t.Dict[Chain, int] = {
    Chain.ETHEREUM: 10_000_000,
    Chain.BASE: 1_000_000,
    Chain.OPTIMISM: 1_000_000,
    Chain.POLYGON: 1_000_000,
    Chain.ARBITRUM_ONE: 1_000_000,
}
#: Source-chain native reserved for the self-sponsored delegation-clearing tx.
CLEAR_DELEGATION_GAS_RESERVE: t.Dict[Chain, int] = {
    Chain.ETHEREUM: 500_000_000_000_000,
    Chain.BASE: 20_000_000_000_000,
    Chain.OPTIMISM: 20_000_000_000_000,
    Chain.POLYGON: 20_000_000_000_000_000,
    Chain.ARBITRUM_ONE: 20_000_000_000_000,
}

EXPLORER_URL = {
    Chain.ARBITRUM_ONE: {
        "tx": "https://arbiscan.io/tx/{tx_hash}",
        "address": "https://arbiscan.io/address/{address}",
    },
    Chain.BASE: {
        "tx": "https://basescan.org/tx/{tx_hash}",
        "address": "https://basescan.org/address/{address}",
    },
    Chain.CELO: {
        "tx": "https://celoscan.io/tx/{tx_hash}",
        "address": "https://celoscan.io/address/{address}",
    },
    Chain.ETHEREUM: {
        "tx": "https://etherscan.io/tx/{tx_hash}",
        "address": "https://etherscan.io/address/{address}",
    },
    Chain.GNOSIS: {
        "tx": "https://gnosis.blockscout.com/tx/{tx_hash}",
        "address": "https://gnosis.blockscout.com/address/{address}",
    },
    Chain.MODE: {
        "tx": "https://explorer.mode.network/tx/{tx_hash}",
        "address": "https://explorer.mode.network/address/{address}",
    },
    Chain.OPTIMISM: {
        "tx": "https://optimistic.etherscan.io/tx/{tx_hash}",
        "address": "https://optimistic.etherscan.io/address/{address}",
    },
    Chain.POLYGON: {
        "tx": "https://polygonscan.com/tx/{tx_hash}",
        "address": "https://polygonscan.com/address/{address}",
    },
    Chain.ROBINHOOD: {
        "tx": "https://robinhoodchain.blockscout.com/tx/{tx_hash}",
        "address": "https://robinhoodchain.blockscout.com/address/{address}",
    },
}


@cache
def get_asset_name(chain: Chain, asset_address: str) -> str:
    """Get token name."""
    if asset_address == ZERO_ADDRESS or is_native_erc20_face(chain, asset_address):
        return get_currency_denom(chain)

    address = to_checksum_if_address(asset_address)
    if WRAPPED_NATIVE_ASSET.get(chain) == address:
        return f"W{get_currency_denom(chain)}"

    for symbol, tokens in ERC20_TOKENS.items():
        if tokens.get(chain) == address:
            return symbol

    return asset_address


def get_asset_symbol(chain: Chain, asset_address: str) -> t.Optional[str]:
    """Get token symbol, read on-chain for tokens `get_asset_name` does not know.

    None when the token has no readable symbol.
    """
    name = get_asset_name(chain, asset_address)
    if name != asset_address:
        return name
    try:
        return _get_erc20_symbol(chain, asset_address) or None
    except Exception:  # pylint: disable=broad-except
        # Not an ERC-20, a non-string symbol() or an RPC error. Failures are
        # not cached, so a transient one is retried on the next call.
        return None


@cache
def _get_erc20_symbol(chain: Chain, asset_address: str) -> str:
    erc20_token = registry_contracts.erc20.get_instance(
        ledger_api=get_default_ledger_api(chain),
        contract_address=asset_address,
    )
    return erc20_token.functions.symbol().call()


@cache
def get_asset_decimals(chain: Chain, asset_address: str) -> int:
    """Get token decimals."""
    if asset_address == ZERO_ADDRESS:
        return NATIVE_CURRENCY_DECIMALS
    erc20_token = registry_contracts.erc20.get_instance(
        ledger_api=get_default_ledger_api(chain),
        contract_address=asset_address,
    )
    return erc20_token.functions.decimals().call()


def format_asset_amount(
    chain: Chain, asset_address: str, amount: int, precision: int = 4
) -> str:
    """Convert smallest unit to human-readable string with token symbol."""
    decimals = get_asset_decimals(chain, asset_address)
    symbol = get_asset_name(chain, asset_address)
    value = amount / (10**decimals)
    return f"{value:.{precision}f} {symbol}"


# TODO: Deprecate in favour of StakingManager method
def get_staking_contract(
    chain: str, staking_program_id: t.Optional[str]
) -> t.Optional[str]:
    """Get staking contract based on the config and the staking program."""
    if staking_program_id == NO_STAKING_PROGRAM_ID or staking_program_id is None:
        return None

    return STAKING[Chain(chain)].get(
        staking_program_id,
        staking_program_id,
    )


def has_retired_staking_programs(chain: t.Union[Chain, str]) -> bool:
    """Whether any program on this chain is retired."""
    return bool(RETIRED_STAKING_PROGRAMS.get(Chain(chain)))


def is_retired_staking_program(
    chain: t.Union[Chain, str], staking_program_id: t.Optional[str]
) -> bool:
    """Whether Pearl no longer stakes on this program, given by id or by address.

    Quickstart's custom contract option stores a raw address as the id.
    """
    chain_enum = Chain(chain)
    retired = RETIRED_STAKING_PROGRAMS.get(chain_enum, frozenset())
    if staking_program_id is None:
        return False
    if staking_program_id in retired:
        return True
    address = staking_program_id.lower()
    return any(
        STAKING[chain_enum].get(program_id, "").lower() == address
        for program_id in retired
    )


def uses_decoupled_activity(chain: Chain, activity_checker: t.Optional[str]) -> bool:
    """Whether the activity checker runs the decoupled-activity (V2) regime."""
    expected = DECOUPLED_ACTIVITY_CHECKERS.get(chain)
    if expected is None or activity_checker is None:
        return False

    return activity_checker.lower() == expected.lower()
