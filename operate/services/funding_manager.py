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

"""Funding manager"""

# pylint: disable=too-many-locals,too-many-statements

import asyncio
import threading
import typing as t
from concurrent.futures import ThreadPoolExecutor
from logging import Logger
from time import time

from aea.crypto.base import LedgerApi
from aea_ledger_ethereum import defaultdict
from autonomy.chain.base import registry_contracts
from autonomy.chain.config import CHAIN_PROFILES, ChainType
from autonomy.chain.exceptions import ChainInteractionError
from web3 import Web3
from web3.exceptions import Web3RPCError

from operate.constants import (
    DEFAULT_FUNDING_REQUESTS_COOLDOWN_SECONDS,
    MASTER_EOA_PLACEHOLDER,
    MASTER_SAFE_PLACEHOLDER,
    MIN_AGENT_BOND,
    MIN_SECURITY_DEPOSIT,
    NO_STAKING_PROGRAM_ID,
    SERVICE_SAFE_PLACEHOLDER,
    ZERO_ADDRESS,
)
from operate.keys import KeysManager
from operate.ledger import (
    get_currency_denom,
    get_default_ledger_api,
    make_chain_ledger_api,
)
from operate.ledger.profiles import (
    CONTRACTS,
    DEFAULT_EOA_THRESHOLD,
    DEFAULT_EOA_TOPUPS,
    DEFAULT_EOA_TOPUPS_WITHOUT_SAFE,
    erc20_tokens_excluding_native_face,
    get_asset_name,
    is_native_erc20_face,
)
from operate.operate_types import (
    Chain,
    ChainAmounts,
    LedgerType,
    OnChainState,
    to_checksum_if_address,
)
from operate.serialization import BigInt
from operate.services.protocol import EthSafeTxBuilder, StakingManager, StakingState
from operate.services.service import NON_EXISTENT_TOKEN, Service
from operate.utils import concurrent_execute
from operate.utils.gnosis import (
    Transfer,
    drain_eoa,
    estimate_transfer_tx_fee,
    get_asset_balance,
    get_owners,
    transfer_batch_from_safe,
    transfer_erc20_from_eoa,
)
from operate.utils.locks import KeyedLocks
from operate.wallet.master import InsufficientFundsException, MasterWalletManager

# An ERC20 `transfer` typically uses ~3x the gas of a native transfer.
# Used to estimate the total native gas an EOA needs to drain its ERC20 balances.
_ERC20_TRANSFER_GAS_MULTIPLIER = 3

# Conservative per-transfer gas estimate used when batching service-safe drain
# txs via Master Safe. eth_estimateGas fails for multi-call batches due to
# non-monotonic gasleft() behavior from the 63/64 EVM forwarding rule across
# nested Gnosis Safe execTransaction calls; this fallback is applied instead.
_GAS_PER_SAFE_B_TRANSFER = 500_000

CLAIM_INTERVAL_SECONDS = 3600
MASTER_EOA_FUNDING_INTERVAL_SECONDS = 3600
# A minimum staking period lasts days, so checking retired programs more often only adds RPC load.
RETIRED_STAKING_CHECK_INTERVAL_SECONDS = 600

if t.TYPE_CHECKING:  # pragma: no cover
    from operate.services.manage import ServiceManager  # pylint: disable=unused-import


class FundingInProgressError(RuntimeError):
    """Raised when an attempt is made to fund a service that is already being funded."""


class DestinationTargets(t.NamedTuple):
    """What a service still needs on its home chain, and what already covers it."""

    targets: t.Dict[str, int]
    """Per-token net shortfall on the home chain (zero entry = covered)."""
    eoa_used: t.Dict[str, int]
    """Per-token home-chain Master EOA balance the requirements counted."""


class FundingManager:  # pylint: disable=too-many-instance-attributes
    """FundingManager"""

    def __init__(
        self,
        keys_manager: KeysManager,
        wallet_manager: MasterWalletManager,
        logger: Logger,
        funding_requests_cooldown_seconds: int = DEFAULT_FUNDING_REQUESTS_COOLDOWN_SECONDS,
    ) -> None:
        """Initialize funding manager."""
        self.keys_manager = keys_manager
        self.wallet_manager = wallet_manager
        self.logger = logger
        self.funding_requests_cooldown_seconds = funding_requests_cooldown_seconds
        self._lock = threading.Lock()
        # Held by a funding run while it moves Master EOA funds, so the
        # funding job cannot spend them mid-run.
        self.master_eoa_lock = threading.Lock()
        # One worker, shared by every funding_job: a job cancelled on re-login
        # leaves its running claim or sweep to finish, and the next job's work
        # queues behind it instead of racing it. The chain tx lock doesn't
        # cover claims or Master EOA funding.
        self._job_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="funding-job"
        )
        self._withdrawal_locks: KeyedLocks[t.Tuple[str, str]] = KeyedLocks()
        self._funding_in_progress: t.Dict[str, bool] = {}
        self._funding_requests_cooldown_until: t.Dict[str, float] = {}
        self.is_for_quickstart = False

    def get_withdrawal_lock(
        self, service_config_id: str, chain: Chain
    ) -> threading.Lock:
        """Return the per-(service, chain) lock guarding service-safe withdrawals."""
        return self._withdrawal_locks.get((service_config_id, chain.value))

    def drain_agents_eoas(
        self, service: Service, withdrawal_address: str, chain: Chain
    ) -> None:
        """Drain the funds out of the service agents EOAs."""
        service_config_id = service.service_config_id
        # Use service's custom RPC from chain_configs
        chain_config = service.chain_configs[chain.value]
        ledger_config = chain_config.ledger_config
        ledger_api = make_chain_ledger_api(chain, rpc=ledger_config.rpc)
        self.logger.info(
            f"Draining service agents {service.name} ({service_config_id=})"
        )
        tokens = self._service_erc20_tokens(service, chain)

        for agent_address in service.agent_addresses:
            ethereum_crypto = self.keys_manager.get_crypto_instance(agent_address)

            token_balances: t.List[t.Tuple[str, BigInt]] = []
            for token_address in tokens:
                token_balance = get_asset_balance(
                    ledger_api=ledger_api,
                    asset_address=token_address,
                    address=agent_address,
                )
                if token_balance == 0:
                    self.logger.info(
                        f"No {get_asset_name(chain, token_address)} to drain from {agent_address} (agent EOA)"
                    )
                    continue
                token_balances.append((token_address, token_balance))

            # Pre-check: agent EOA must hold enough native gas to pay for the
            # pending ERC20 transfers AND the final native drain.
            native_balance = ledger_api.get_balance(agent_address)
            try:
                native_transfer_fee = estimate_transfer_tx_fee(
                    chain=chain,
                    sender_address=agent_address,
                    to=withdrawal_address,
                    ledger_api=ledger_api,
                )
                # ERC20 transfers cost ~_ERC20_TRANSFER_GAS_MULTIPLIER × native;
                # the trailing native drain itself costs one native transfer.
                required_gas = (
                    native_transfer_fee
                    * _ERC20_TRANSFER_GAS_MULTIPLIER
                    * len(token_balances)
                    + native_transfer_fee
                )
                # update_with_gas_estimate inside estimate_transfer_tx_fee
                # uses raise_on_try=False, so a failed eth_estimateGas leaves
                # tx['gas']=0 → fee=0. Treat that as proof of insufficient gas.
                gas_insufficient = (
                    native_transfer_fee == 0 or native_balance < required_gas
                )
            except (Web3RPCError, ChainInteractionError) as e:
                # The estimate itself can fail with "insufficient funds for
                # gas * price + value" when the EOA cannot even pay for the
                # eth_estimateGas dry-run — that's already proof the EOA is
                # too gas-poor to drain anything.
                if "insufficient funds" not in str(e).lower():
                    raise
                native_transfer_fee = 0
                required_gas = 0
                gas_insufficient = True

            if gas_insufficient:
                if token_balances:
                    raise InsufficientFundsException(
                        f"Agent EOA {agent_address} has insufficient "
                        f"{get_currency_denom(chain)} on chain {chain.name} to pay "
                        f"gas for draining {len(token_balances)} ERC20 balance(s) "
                        f"and the native balance. Balance: {native_balance}, "
                        f"required (approx): {required_gas}.",
                        chain=chain.value,
                    )

                self.logger.info(
                    f"Skipping native drain from {agent_address} (agent EOA): "
                    f"dust balance {native_balance} {get_currency_denom(chain)} "
                    f"≤ estimated tx fee {native_transfer_fee}."
                )
                continue

            for token_address, token_balance in token_balances:
                token_name = get_asset_name(chain, token_address)
                self.logger.info(
                    f"Draining {token_balance} {token_name} from {agent_address} (agent EOA) to {withdrawal_address}"
                )
                transfer_erc20_from_eoa(
                    ledger_api=ledger_api,
                    crypto=ethereum_crypto,
                    token=token_address,
                    to=withdrawal_address,
                    amount=token_balance,
                )

            balance = ledger_api.get_balance(agent_address)
            self.logger.info(
                f"Draining {balance} (approx) {get_currency_denom(chain)} from {agent_address} (agent) to {withdrawal_address}"
            )
            try:
                drain_eoa(
                    ledger_api=ledger_api,
                    crypto=ethereum_crypto,
                    withdrawal_address=withdrawal_address,
                    chain_id=chain.id,
                )
                self.logger.info(f"{service.name} signer drained")
            except InsufficientFundsException as exc:
                # An empty agent EOA is normal during service teardown
                # (the pre-flight check at line 184 already screens cases
                # where remaining work depends on this drain succeeding).
                # Log and continue rather than abort sibling drains.
                self.logger.warning(f"Skipping drain of {agent_address}: {exc}")

    def _execute_service_safe_transfers(  # pylint: disable=too-many-arguments
        self,
        ledger_api: LedgerApi,
        sftxb: EthSafeTxBuilder,
        service: Service,
        chain: Chain,
        service_safe: str,
        transfers: t.List[Transfer],
        require_all: bool = False,
    ) -> None:
        """Execute transfers out of the service Safe.

        Agent-owned Safes batch all transfers in one MultiSend tx signed by
        the agent key; master-owned Safes send one outer Master Safe tx per
        transfer (batching all into one tx exceeds gas-estimation limits on
        some RPC providers). ``require_all`` raises when the agent-owned
        batch pre-filter drops any of the requested transfers.
        """
        wallet = self.wallet_manager.load(chain.ledger_type)
        master_safe = wallet.safes[chain]
        owners = get_owners(ledger_api=ledger_api, safe=service_safe)

        if set(owners) == set(service.agent_addresses):
            ethereum_crypto = self.keys_manager.get_crypto_instance(
                service.agent_addresses[0]
            )
            result = transfer_batch_from_safe(
                ledger_api=ledger_api,
                crypto=ethereum_crypto,
                safe=service_safe,
                multisend_address=CONTRACTS[chain]["multisend"],
                transfers=transfers,
            )
            if require_all and len(result.sent) != len(transfers):
                raise RuntimeError(
                    f"Service safe transfer executed {len(result.sent)} of "
                    f"{len(transfers)} due transfer(s) on chain {chain.value}."
                )
        elif set(owners) == {master_safe}:
            # Each Safe B execTransaction hash embeds a specific Safe B
            # nonce: read it once and assign sequential nonces in batch
            # order so all pairs are valid within one outer tx.
            base_nonce = (
                registry_contracts.gnosis_safe.get_instance(
                    ledger_api=ledger_api,
                    contract_address=service_safe,
                )
                .functions.nonce()
                .call()
            )
            # eth_estimateGas fails for multi-call batches because the
            # 63/64 gas-forwarding rule across nested Safe execTransaction
            # calls makes the binary search non-convergent. Supply a
            # conservative per-transfer fallback so the outer tx is
            # submitted with a workable gas limit when estimation fails.
            gas_fallback = len(transfers) * _GAS_PER_SAFE_B_TRANSFER
            tx = sftxb.new_tx(gas_fallback=gas_fallback)
            for i, (to, asset, amount) in enumerate(transfers):
                if asset == ZERO_ADDRESS:
                    messages = sftxb.get_safe_b_native_transfer_messages(
                        safe_b_address=service_safe,
                        to=to,
                        amount=amount,
                        nonce=base_nonce + i,
                    )
                else:
                    messages = sftxb.get_safe_b_erc20_transfer_messages(
                        safe_b_address=service_safe,
                        token=asset,
                        to=to,
                        amount=amount,
                        nonce=base_nonce + i,
                    )
                for message in messages:
                    tx.add(message)
            receipt = tx.settle()
            # TxSettler returns None on timeout (no receipt) and does not raise
            # on a reverted receipt, so check both explicitly: a None receipt
            # means we never confirmed the tx, and status 0 means an inner
            # execTransaction failed.
            #
            # This relies on safeTxGas == 0 (the EthSafeTxBuilder default): a
            # failed inner execTransaction only reverts the outer tx (status 0)
            # when safeTxGas is 0. If safeTxGas ever becomes configurable, the
            # Safe would swallow the inner failure (ExecutionFailure event,
            # outer status 1) and this guard — plus any require_all check —
            # would have to assert one ExecutionSuccess event per transfer.
            if receipt is None:
                raise ChainInteractionError(
                    f"Batched service safe transfer timed out on {chain.value} "
                    f"(assuming failure; {len(transfers)} transfer(s))."
                )
            if receipt.get("status") == 0:
                raise ChainInteractionError(
                    "Batched service safe transfer reverted on-chain "
                    f"({len(transfers)} transfer(s) on {chain.value})."
                )
        else:
            raise RuntimeError(
                f"Cannot transfer from service safe: unrecognized owner set {owners=}"
            )

    def drain_service_safe(  # pylint: disable=too-many-locals
        self, service: Service, withdrawal_address: str, chain: Chain
    ) -> None:
        """Drain the funds out of the service safe."""
        service_config_id = service.service_config_id
        self.logger.info(f"Draining service safe {service.name} ({service_config_id=})")
        chain_config = service.chain_configs[chain.value]
        chain_data = chain_config.chain_data
        ledger_config = chain_config.ledger_config
        # Use service's custom RPC from chain_configs
        ledger_api = make_chain_ledger_api(chain, rpc=ledger_config.rpc)
        withdrawal_address = Web3.to_checksum_address(withdrawal_address)
        service_safe = chain_data.multisig
        wallet = self.wallet_manager.load(chain.ledger_type)
        sftxb = EthSafeTxBuilder(
            rpc=ledger_config.rpc,
            wallet=wallet,
            contracts=CONTRACTS[ledger_config.chain],
            chain_type=ChainType(ledger_config.chain.value),
        )

        # Collect drainable amounts: ERC20 tokens first, native last.
        tokens = self._service_erc20_tokens(service, chain)

        to_drain: t.List[Transfer] = []
        for token_address in tokens:
            token_instance = registry_contracts.erc20.get_instance(
                ledger_api=ledger_api,
                contract_address=token_address,
            )
            balance = token_instance.functions.balanceOf(service_safe).call()
            token_name = get_asset_name(chain, token_address)
            if balance == 0:
                self.logger.info(
                    f"No {token_name} to drain from service safe: {service_safe}"
                )
                continue

            self.logger.info(
                f"Draining {balance} {token_name} from {service_safe} (service safe) to {withdrawal_address}"
            )
            to_drain.append(
                Transfer(to=withdrawal_address, asset=token_address, amount=balance)
            )

        balance = ledger_api.get_balance(service_safe)
        if balance == 0:
            self.logger.info(
                f"No {get_currency_denom(chain)} to drain from service safe: {service_safe}"
            )
        else:
            self.logger.info(
                f"Draining {balance} {get_currency_denom(chain)} from {service_safe} (service safe) to {withdrawal_address}"
            )
            to_drain.append(
                Transfer(to=withdrawal_address, asset=ZERO_ADDRESS, amount=balance)
            )

        if to_drain:
            self._execute_service_safe_transfers(
                ledger_api=ledger_api,
                sftxb=sftxb,
                service=service,
                chain=chain,
                service_safe=service_safe,
                transfers=to_drain,
            )
            self.logger.info(
                f"Service safe {service.name} drained ({service_config_id=})"
            )
        else:
            self.logger.info(
                f"Service safe {service.name} had nothing to drain "
                f"({service_config_id=})"
            )

    def _service_erc20_tokens(self, service: Service, chain: Chain) -> t.Set[str]:
        """ERC-20s a service may hold on a chain (known ones plus its requirements), each once."""
        required = service.chain_configs[
            chain.value
        ].chain_data.user_params.fund_requirements.keys()
        tokens: t.Set[str] = set()
        for token in set(erc20_tokens_excluding_native_face(chain)) | set(required):
            if token == ZERO_ADDRESS or is_native_erc20_face(chain, token):
                continue
            address = to_checksum_if_address(token)
            if not Web3.is_address(address):
                self.logger.warning(
                    f"Skipping invalid token address in config: {token!r} "
                    f"(service_config_id={service.service_config_id}, chain={chain.value})"
                )
                continue
            tokens.add(address)
        return tokens

    def get_safe_withdrawable_balance(
        self, service: Service, chain: Chain
    ) -> t.Dict[str, t.Any]:
        """Return per-token withdrawable balances for the Agent Safe.

        For native tokens, the withdrawable amount is the safe balance minus
        the full balance (Safes do not pay their own gas — the signer EOA does).

        Returns a dict with ``withdrawable_amounts`` (token_address -> wei str).
        """
        chain_config = service.chain_configs[chain.value]
        chain_data = chain_config.chain_data
        ledger_config = chain_config.ledger_config
        ledger_api = make_chain_ledger_api(chain, rpc=ledger_config.rpc)
        service_safe = chain_data.multisig

        # Collect all token addresses in scope
        tokens = self._service_erc20_tokens(service, chain)

        withdrawable_amounts: t.Dict[str, str] = {}

        # Native balance — fully withdrawable (Safe gas is paid by signer EOA)
        native_balance = ledger_api.get_balance(service_safe)
        withdrawable_amounts[ZERO_ADDRESS] = str(native_balance)

        # ERC20 balances
        for token_address in tokens:
            token_instance = registry_contracts.erc20.get_instance(
                ledger_api=ledger_api,
                contract_address=token_address,
            )
            balance = token_instance.functions.balanceOf(service_safe).call()
            withdrawable_amounts[token_address] = str(balance)

        return {
            "withdrawable_amounts": withdrawable_amounts,
        }

    def partial_withdraw_service_safe(  # pylint: disable=too-many-locals
        self,
        service: Service,
        amounts: t.Dict[str, str],
        chain: Chain,
    ) -> None:
        """Withdraw user-specified amounts from Agent Safe to Master Safe.

        ``amounts`` maps token addresses to wei-string amounts.  Zero or
        absent entries are skipped (no-op).  ERC20 tokens are transferred
        before native to avoid depleting gas before ERC20 transfers.
        """
        # Filter out zero / absent entries; reject negative amounts
        effective: t.Dict[str, int] = {}
        for addr, val in amounts.items():
            try:
                parsed = int(val)
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"Invalid amount for {addr}: expected integer or numeric string"
                ) from exc
            if parsed < 0:
                raise ValueError(f"Negative amount for {addr}: {parsed}")
            if parsed > 0:
                effective[addr] = parsed
        if not effective:
            self.logger.info(
                "partial_withdraw_service_safe: no non-zero amounts, no-op"
            )
            return

        service_config_id = service.service_config_id
        self.logger.info(
            f"Partial withdrawal from service safe {service.name} "
            f"({service_config_id=}): {len(effective)} token(s)"
        )
        chain_config = service.chain_configs[chain.value]
        chain_data = chain_config.chain_data
        ledger_config = chain_config.ledger_config
        ledger_api = make_chain_ledger_api(chain, rpc=ledger_config.rpc)
        service_safe = chain_data.multisig
        wallet = self.wallet_manager.load(chain.ledger_type)
        master_safe = wallet.safes[chain]
        withdrawal_address = Web3.to_checksum_address(master_safe)

        # Per-(service, chain) lock prevents TOCTOU races from concurrent
        # withdrawal requests on the same service safe without blocking
        # unrelated funding operations or withdrawals on other services/chains.
        withdrawal_lock = self.get_withdrawal_lock(
            service_config_id=service_config_id, chain=chain
        )

        with withdrawal_lock:
            # Re-validate against live balances (Safe gas is paid by signer EOA)
            for token_address, requested in effective.items():
                if token_address == ZERO_ADDRESS:
                    withdrawable = ledger_api.get_balance(service_safe)
                else:
                    if not Web3.is_address(token_address):
                        raise ValueError(f"Invalid token address: {token_address!r}")
                    token_instance = registry_contracts.erc20.get_instance(
                        ledger_api=ledger_api,
                        contract_address=token_address,
                    )
                    withdrawable = token_instance.functions.balanceOf(
                        service_safe
                    ).call()

                if requested > withdrawable:
                    raise ValueError(
                        f"Requested amount for {token_address} on {chain.value} "
                        f"exceeds withdrawable balance."
                    )

            sftxb = EthSafeTxBuilder(
                rpc=ledger_config.rpc,
                wallet=wallet,
                contracts=CONTRACTS[ledger_config.chain],
                chain_type=ChainType(ledger_config.chain.value),
            )

            # ERC20 tokens first (avoids depleting native gas before ERC20 transfers)
            to_withdraw: t.List[Transfer] = []
            for token_address, amount in effective.items():
                if token_address == ZERO_ADDRESS:
                    continue
                token_name = get_asset_name(chain, token_address)
                self.logger.info(
                    f"Partial withdraw {amount} {token_name} from "
                    f"{service_safe} to {withdrawal_address}"
                )
                to_withdraw.append(
                    Transfer(to=withdrawal_address, asset=token_address, amount=amount)
                )

            # Native transfer last
            native_amount = effective.get(ZERO_ADDRESS, 0)
            if native_amount > 0:
                self.logger.info(
                    f"Partial withdraw {native_amount} "
                    f"{get_currency_denom(chain)} from "
                    f"{service_safe} to {withdrawal_address}"
                )
                to_withdraw.append(
                    Transfer(
                        to=withdrawal_address,
                        asset=ZERO_ADDRESS,
                        amount=native_amount,
                    )
                )

            self._execute_service_safe_transfers(
                ledger_api=ledger_api,
                sftxb=sftxb,
                service=service,
                chain=chain,
                service_safe=service_safe,
                transfers=to_withdraw,
                require_all=True,
            )

        self.logger.info(
            f"Partial withdrawal from service safe {service.name} "
            f"complete ({service_config_id=})"
        )

    # -------------------------------------------------------------------------------------
    # -------------------------------------------------------------------------------------

    def _compute_protocol_asset_requirements(self, service: Service) -> ChainAmounts:
        """Computes the protocol asset requirements to deploy on-chain and stake (if necessary)"""

        self.logger.info(
            f"[FUNDING MANAGER] Computing protocol asset requirements for service {service.service_config_id}"
        )
        protocol_asset_requirements = ChainAmounts()

        for chain, chain_config in service.chain_configs.items():
            user_params = chain_config.chain_data.user_params
            number_of_agents = len(service.agent_addresses)

            requirements: defaultdict = defaultdict(BigInt)

            if (
                not user_params.use_staking
                or not user_params.staking_program_id
                or user_params.staking_program_id == NO_STAKING_PROGRAM_ID
            ):
                # A no_staking deploy of a bonded service bonds nothing new.
                cost_of_bond = (
                    0
                    if self._is_fully_bonded(chain, chain_config)
                    else user_params.cost_of_bond
                )
                protocol_agent_bonds = BigInt(
                    max(MIN_AGENT_BOND, cost_of_bond) * number_of_agents
                )
                protocol_security_deposit = max(MIN_SECURITY_DEPOSIT, cost_of_bond)
                staking_agent_bonds = BigInt(0)
                staking_security_deposit = BigInt(0)
            else:
                protocol_agent_bonds = BigInt(MIN_AGENT_BOND * number_of_agents)
                protocol_security_deposit = MIN_SECURITY_DEPOSIT

                # Use service's custom RPC from chain_configs
                ledger_config = chain_config.ledger_config
                staking_manager = StakingManager(
                    chain=Chain(chain), rpc=ledger_config.rpc
                )
                staking_params = staking_manager.get_staking_params(
                    staking_contract=staking_manager.get_staking_contract(
                        staking_program_id=user_params.staking_program_id,
                    ),
                )

                staking_agent_bonds = BigInt(
                    staking_params["min_staking_deposit"] * number_of_agents
                )
                staking_security_deposit = BigInt(staking_params["min_staking_deposit"])
                staking_token = staking_params["staking_token"]
                requirements[staking_token] += staking_agent_bonds
                requirements[staking_token] += staking_security_deposit

                for token, amount in staking_params[
                    "additional_staking_tokens"
                ].items():
                    requirements[token] = BigInt(amount)

            requirements[ZERO_ADDRESS] += protocol_agent_bonds
            requirements[ZERO_ADDRESS] += protocol_security_deposit

            master_safe = self._resolve_master_safe(Chain(chain))

            protocol_asset_requirements[chain] = {master_safe: dict(requirements)}

        return protocol_asset_requirements

        # TODO address this comment
        # This computation assumes the service will be/has been minted with these
        # parameters. Otherwise, these values should be retrieved on-chain as follows:
        # - agent_bonds: by combining the output of ServiceRegistry .getAgentParams .getService
        #   and ServiceRegistryTokenUtility .getAgentBond
        # - security_deposit: as the maximum agent bond.

    @staticmethod
    def _is_fully_bonded(chain: str, chain_config: t.Any) -> bool:
        """Whether the registry holds the service's security deposit and agent bonds."""
        service_id = chain_config.chain_data.token
        if service_id == NON_EXISTENT_TOKEN:
            return False
        ledger_api = make_chain_ledger_api(
            Chain(chain), rpc=chain_config.ledger_config.rpc
        )
        service_registry = registry_contracts.service_registry.get_instance(
            ledger_api=ledger_api,
            contract_address=CHAIN_PROFILES[chain]["service_registry"],
        )
        state = service_registry.functions.getService(service_id).call()[6]
        return state in (OnChainState.FINISHED_REGISTRATION, OnChainState.DEPLOYED)

    def _compute_protocol_bonded_assets(  # pylint: disable=too-many-locals,too-many-statements
        self, service: Service
    ) -> ChainAmounts:
        """Computes the bonded assets: current agent bonds and current security deposit"""

        protocol_bonded_assets = ChainAmounts()

        for chain, chain_config in service.chain_configs.items():
            bonded_assets: defaultdict = defaultdict(BigInt)
            ledger_config = chain_config.ledger_config
            user_params = chain_config.chain_data.user_params

            if not self.wallet_manager.exists(ledger_config.chain.ledger_type):
                protocol_bonded_assets[chain] = {
                    MASTER_SAFE_PLACEHOLDER: dict(bonded_assets)
                }
                continue

            wallet = self.wallet_manager.load(ledger_config.chain.ledger_type)
            # Use service's custom RPC from chain_configs
            ledger_api = make_chain_ledger_api(Chain(chain), rpc=ledger_config.rpc)
            staking_manager = StakingManager(Chain(chain), rpc=ledger_config.rpc)

            if Chain(chain) not in wallet.safes:
                protocol_bonded_assets[chain] = {
                    MASTER_SAFE_PLACEHOLDER: dict(bonded_assets)
                }
                continue

            master_safe = wallet.safes[Chain(chain)]

            service_id = chain_config.chain_data.token
            if service_id == NON_EXISTENT_TOKEN:
                protocol_bonded_assets[chain] = {master_safe: dict(bonded_assets)}
                continue

            # os.environ["CUSTOM_CHAIN_RPC"] = ledger_config.rpc  # TODO do we need this?

            # Fetch on-chain data
            service_registry = registry_contracts.service_registry.get_instance(
                ledger_api=ledger_api,
                contract_address=CHAIN_PROFILES[chain]["service_registry"],
            )
            (
                service_info,
                operator_balance,
                current_staking_program,
            ) = concurrent_execute(
                (service_registry.functions.getService(service_id).call, ()),
                (
                    service_registry.functions.getOperatorBalance(
                        master_safe, service_id
                    ).call,
                    (),
                ),
                (staking_manager.get_current_staking_program, (service_id,)),
            )

            # Determine bonded native amount
            operator_balance = BigInt(operator_balance)
            security_deposit = BigInt(service_info[0])
            service_state = service_info[6]
            agent_ids = service_info[7]

            if (
                OnChainState.ACTIVE_REGISTRATION
                <= service_state
                < OnChainState.TERMINATED_BONDED
            ):
                bonded_assets[ZERO_ADDRESS] += security_deposit

            bonded_assets[ZERO_ADDRESS] += operator_balance

            # Determine bonded token amount for staking programs
            target_staking_program = user_params.staking_program_id
            staking_contract = staking_manager.get_staking_contract(
                staking_program_id=current_staking_program or target_staking_program,
            )

            if not staking_contract:
                return ChainAmounts(bonded_assets)

            staking_manager = StakingManager(Chain(chain), rpc=ledger_config.rpc)
            staking_params = staking_manager.get_staking_params(
                staking_contract=staking_contract,
            )

            service_registry_token_utility_address = staking_params[
                "service_registry_token_utility"
            ]
            service_registry_token_utility = (
                registry_contracts.service_registry_token_utility.get_instance(
                    ledger_api=ledger_api,
                    contract_address=service_registry_token_utility_address,
                )
            )

            (
                *agent_instances_and_bonds,
                token_bond,
                security_deposits,
                staking_state,
            ) = concurrent_execute(
                *(
                    [
                        (
                            service_registry.functions.getInstancesForAgentId(
                                service_id, agent_id
                            ).call,
                            (),
                        )
                        for agent_id in agent_ids
                    ]
                    + [
                        (
                            service_registry_token_utility.functions.getAgentBond(
                                service_id, agent_id
                            ).call,
                            (),
                        )
                        for agent_id in agent_ids
                    ]
                    + [
                        (
                            service_registry_token_utility.functions.getOperatorBalance(
                                master_safe, service_id
                            ).call,
                            (),
                        ),
                        (
                            service_registry_token_utility.functions.mapServiceIdTokenDeposit(
                                service_id
                            ).call,
                            (),
                        ),
                        (
                            staking_manager.staking_state,
                            (service_id, staking_params["staking_contract"]),
                        ),
                    ]
                ),
            )

            agent_bonds = BigInt(0)
            for agent_instances, agent_bond in zip(
                agent_instances_and_bonds[: len(agent_ids)],
                agent_instances_and_bonds[len(agent_ids) :],
            ):
                num_agent_instances = agent_instances[0]
                agent_bonds += BigInt(num_agent_instances * agent_bond)

            if service_state == OnChainState.TERMINATED_BONDED:
                num_agent_instances = service_info[5]
                agent_bonds += BigInt(num_agent_instances * token_bond)

            security_deposit = BigInt(0)
            if (
                OnChainState.ACTIVE_REGISTRATION
                <= service_state
                < OnChainState.TERMINATED_BONDED
            ):
                security_deposit = BigInt(security_deposits[1])

            bonded_assets[staking_params["staking_token"]] += agent_bonds
            bonded_assets[staking_params["staking_token"]] += security_deposit

            if staking_state in (StakingState.STAKED, StakingState.EVICTED):
                for token, amount in staking_params[
                    "additional_staking_tokens"
                ].items():
                    bonded_assets[token] += BigInt(amount)

            protocol_bonded_assets[chain] = {master_safe: dict(bonded_assets)}

        return protocol_bonded_assets

    @staticmethod
    def _compute_shortfalls(
        balances: ChainAmounts,
        thresholds: ChainAmounts,
        topups: ChainAmounts,
    ) -> ChainAmounts:
        """Compute shortfall per chain/address/asset: if balance < threshold, shortfall = topup - balance, else 0"""
        shortfalls = ChainAmounts()

        for chain, addresses in thresholds.items():
            shortfalls.setdefault(chain, {})
            for address, assets in addresses.items():
                shortfalls[chain].setdefault(address, {})
                for asset, threshold in assets.items():
                    balance = balances.get(chain, {}).get(address, {}).get(asset, 0)
                    topup = topups.get(chain, {}).get(address, {}).get(asset, 0)
                    if balance < threshold:
                        shortfalls[chain][address][asset] = max(topup - balance, 0)
                    else:
                        shortfalls[chain][address][asset] = 0

        return shortfalls

    def _resolve_master_eoa(self, chain: Chain) -> str:
        if self.wallet_manager.exists(chain.ledger_type):
            wallet = self.wallet_manager.load(chain.ledger_type)
            return wallet.address
        return MASTER_EOA_PLACEHOLDER

    def _resolve_master_safe(self, chain: Chain) -> str:
        if self.wallet_manager.exists(chain.ledger_type):
            wallet = self.wallet_manager.load(chain.ledger_type)
            if chain in wallet.safes:
                return wallet.safes[chain]
        return MASTER_SAFE_PLACEHOLDER

    def _aggregate_as_master_safe_amounts(self, *amounts: ChainAmounts) -> ChainAmounts:
        output = ChainAmounts()
        for amts in amounts:
            for chain_str, addresses in amts.items():
                chain = Chain(chain_str)
                master_safe = self._resolve_master_safe(chain)
                master_safe_dict = output.setdefault(chain_str, {}).setdefault(
                    master_safe, {}
                )
                for _, assets in addresses.items():
                    for asset, amount in assets.items():
                        master_safe_dict[asset] = (
                            master_safe_dict.get(asset, 0) + amount
                        )

        return output

    def _split_excess_assets_master_eoa_balances(
        self, balances: ChainAmounts
    ) -> t.Tuple[ChainAmounts, ChainAmounts]:
        """Splits excess balances from master EOA only on chains without a Master Safe."""
        excess_balance = ChainAmounts()
        remaining_balance = ChainAmounts()

        for chain_str, addresses in balances.items():
            chain = Chain(chain_str)
            master_safe = self._resolve_master_safe(chain)
            for address, assets in addresses.items():
                for asset, amount in assets.items():
                    if master_safe == MASTER_SAFE_PLACEHOLDER:
                        remaining = self._eoa_retained(
                            chain, asset, amount
                        )  # When transferring, the Master Safe will be already created, that is why we are only retaining DEFAULT_EOA_TOPUPS
                        excess = amount - remaining
                    else:
                        remaining = amount
                        excess = 0

                    excess_balance.setdefault(chain_str, {}).setdefault(
                        master_safe, {}
                    )[asset] = excess
                    remaining_balance.setdefault(chain_str, {}).setdefault(address, {})[
                        asset
                    ] = remaining

        return excess_balance, remaining_balance

    @staticmethod
    def _eoa_retained(chain: Chain, asset: str, amount: int) -> int:
        """Part of a Master EOA balance it keeps as its own reserve."""
        return min(amount, DEFAULT_EOA_TOPUPS[chain].get(asset, 0))

    @staticmethod
    def _split_critical_eoa_shortfalls(
        balances: ChainAmounts, shortfalls: ChainAmounts
    ) -> t.Tuple[ChainAmounts, ChainAmounts]:
        """Splits critical EOA shortfalls in two: the first split containins the native shortfalls whose balance is < threshold / 2. The second one, contains the remaining shortfalls. This is to ensure EOA operational balance."""
        critical_shortfalls = ChainAmounts()
        remaining_shortfalls = ChainAmounts()

        for chain_str, addresses in shortfalls.items():
            chain = Chain(chain_str)
            for address, assets in addresses.items():
                for asset, amount in assets.items():
                    if asset == ZERO_ADDRESS and balances[chain_str][address][
                        asset
                    ] < int(
                        DEFAULT_EOA_TOPUPS[chain][asset] / 4
                    ):  # TODO Ensure that this is enough to pay a transfer tx at least.
                        critical_shortfalls.setdefault(chain_str, {}).setdefault(
                            address, {}
                        )[asset] = amount
                        remaining_shortfalls.setdefault(chain_str, {}).setdefault(
                            address, {}
                        )[asset] = 0
                    else:
                        critical_shortfalls.setdefault(chain_str, {}).setdefault(
                            address, {}
                        )[asset] = 0
                        remaining_shortfalls.setdefault(chain_str, {}).setdefault(
                            address, {}
                        )[asset] = amount

        return critical_shortfalls, remaining_shortfalls

    def _get_master_safe_balances(
        self, thresholds: ChainAmounts, service: t.Optional[Service] = None
    ) -> ChainAmounts:
        output = ChainAmounts()
        batch_calls_args = {}
        for chain_str, addresses in thresholds.items():
            chain = Chain(chain_str)
            master_safe = self._resolve_master_safe(chain)
            output.setdefault(chain_str, {}).setdefault(master_safe, {})

            # Use service's custom RPC if available, otherwise use default
            if service and chain_str in service.chain_configs:
                ledger_api = make_chain_ledger_api(
                    chain, rpc=service.chain_configs[chain_str].ledger_config.rpc
                )
            else:
                ledger_api = get_default_ledger_api(chain)

            for _, assets in addresses.items():
                for asset, _ in assets.items():
                    batch_calls_args[
                        (
                            ledger_api,
                            asset,
                            master_safe,
                            False,
                        )
                    ] = (
                        chain_str,
                        master_safe,
                        asset,
                    )

        batch_calls_results = concurrent_execute(
            *[(get_asset_balance, args) for args in batch_calls_args.keys()]
        )
        for args, balance in zip(batch_calls_args.keys(), batch_calls_results):
            chain_str, master_safe, asset = batch_calls_args[args]
            output[chain_str][master_safe][asset] = balance

        return output

    def _get_master_eoa_balances(
        self, thresholds: ChainAmounts, service: t.Optional[Service] = None
    ) -> ChainAmounts:
        output = ChainAmounts()
        batch_calls_args = {}
        for chain_str, addresses in thresholds.items():
            chain = Chain(chain_str)
            master_eoa = self._resolve_master_eoa(chain)
            output.setdefault(chain_str, {}).setdefault(master_eoa, {})

            # Use service's custom RPC if available, otherwise use default
            if service and chain_str in service.chain_configs:
                ledger_api = make_chain_ledger_api(
                    chain, rpc=service.chain_configs[chain_str].ledger_config.rpc
                )
            else:
                ledger_api = get_default_ledger_api(chain)

            for _, assets in addresses.items():
                for asset, _ in assets.items():
                    batch_calls_args[
                        (
                            ledger_api,
                            asset,
                            master_eoa,
                            False,
                        )
                    ] = (
                        chain_str,
                        master_eoa,
                        asset,
                    )

        batch_calls_results = concurrent_execute(
            *[(get_asset_balance, args) for args in batch_calls_args.keys()]
        )
        for args, balance in zip(batch_calls_args.keys(), batch_calls_results):
            chain_str, master_eoa, asset = batch_calls_args[args]
            output[chain_str][master_eoa][asset] = balance

        return output

    def fund_master_eoa(self) -> None:
        """Fund Master EOA"""
        with self.master_eoa_lock:
            self._fund_master_eoa()

    def _fund_master_eoa(self) -> None:
        if not self.wallet_manager.exists(LedgerType.ETHEREUM):
            self.logger.warning(
                "[FUNDING MANAGER] Cannot fund Master EOA: No Ethereum wallet available."
            )
            return

        master_wallet = self.wallet_manager.load(
            ledger_type=LedgerType.ETHEREUM
        )  # Only for ethereum for now
        self.logger.info(
            f"[FUNDING MANAGER] Funding Master EOA {master_wallet.address}"
        )
        master_eoa_topups = ChainAmounts(
            {
                chain.value: {
                    self._resolve_master_eoa(chain): dict(DEFAULT_EOA_TOPUPS[chain])
                }
                for chain in master_wallet.safes
            }
        )
        master_eoa_balances = self._get_master_eoa_balances(master_eoa_topups)
        master_safe_balance = self._get_master_safe_balances(master_eoa_topups)
        master_eoa_shortfalls = self._compute_shortfalls(
            balances=master_eoa_balances,
            thresholds=master_eoa_topups * DEFAULT_EOA_THRESHOLD,
            topups=master_eoa_topups,
        )
        possible_to_fund_shortfalls = ChainAmounts(
            {
                chain_str: {
                    address: {
                        asset: min(
                            amount,
                            master_safe_balance.get(chain_str, {})
                            .get(self._resolve_master_safe(Chain(chain_str)), {})
                            .get(asset, 0),
                        )
                        for asset, amount in assets.items()
                    }
                    for address, assets in addresses.items()
                }
                for chain_str, addresses in master_eoa_shortfalls.items()
            }
        )
        self.fund_chain_amounts(possible_to_fund_shortfalls)

    def funding_requirements(self, service: Service) -> t.Dict:
        """Funding requirements"""
        return self._funding_requirements(service)[0]

    def _funding_requirements(  # pylint: disable=too-many-locals
        self, service: Service
    ) -> t.Tuple[t.Dict, t.Dict[str, int]]:
        """Funding requirements, and the home-chain Master EOA balance they counted."""
        balances: ChainAmounts
        protocol_bonded_assets: ChainAmounts
        protocol_asset_requirements: ChainAmounts
        refill_requirements: ChainAmounts
        total_requirements: ChainAmounts
        chains = [Chain(chain_str) for chain_str in service.chain_configs.keys()]

        (
            protocol_thresholds,
            protocol_balances,
        ) = concurrent_execute(
            (self._compute_protocol_asset_requirements, (service,)),
            (self._compute_protocol_bonded_assets, (service,)),
        )
        protocol_topups = protocol_thresholds
        protocol_shortfalls = self._compute_shortfalls(
            balances=protocol_balances,
            thresholds=protocol_thresholds,
            topups=protocol_topups,
        )

        # Initial service shortfall
        # We assume that if the service safe is created in any chain,
        # we have requested the funding already.
        service_initial_topup = service.get_initial_funding_amounts()
        if self.is_for_quickstart:
            service_initial_shortfalls = self.compute_service_initial_shortfalls(
                service
            )
        elif not all(
            SERVICE_SAFE_PLACEHOLDER in addresses
            for addresses in service_initial_topup.values()
        ):
            service_initial_shortfalls = ChainAmounts()
        else:
            service_initial_shortfalls = service_initial_topup

        # Service funding requests
        service_config_id = service.service_config_id
        funding_in_progress = self._funding_in_progress.get(service_config_id, False)
        now = time()
        if funding_in_progress:
            funding_requests = ChainAmounts()
            funding_requests_cooldown = False
        elif now < self._funding_requests_cooldown_until.get(service_config_id, 0):
            funding_requests = ChainAmounts()
            funding_requests_cooldown = True
        elif self.is_for_quickstart:
            funding_requests = ChainAmounts()
            funding_requests_cooldown = False
        else:
            funding_requests = service.get_funding_requests()
            funding_requests_cooldown = False

        # Master EOA shortfall
        master_eoa_topups = ChainAmounts()
        for chain in chains:
            chain_str = chain.value
            master_eoa = self._resolve_master_eoa(chain)
            master_safe = self._resolve_master_safe(chain)

            if master_safe != MASTER_SAFE_PLACEHOLDER:
                master_eoa_topups[chain_str] = {
                    master_eoa: dict(DEFAULT_EOA_TOPUPS[chain])
                }
            else:
                master_eoa_topups[chain_str] = {
                    master_eoa: dict(DEFAULT_EOA_TOPUPS_WITHOUT_SAFE[chain])
                }

            # Set the topup for MasterEOA for remaining tokens to 0 if they don't exist
            # This ensures that the balances of MasterEOA are collected for relevant tokens
            all_assets = {ZERO_ADDRESS} | {
                asset
                for addresses in (
                    protocol_topups[chain_str],
                    service_initial_topup[chain_str],
                )
                for assets in addresses.values()
                for asset in assets
            }
            for asset in all_assets:
                master_eoa_topups[chain_str][master_eoa].setdefault(asset, 0)

        master_eoa_thresholds = master_eoa_topups // 2
        master_eoa_balances = self._get_master_eoa_balances(
            master_eoa_thresholds, service=service
        )

        # BEGIN Bridging patch: remove excess balances for chains without a Safe:
        (
            excess_master_eoa_balances,
            master_eoa_balances,
        ) = self._split_excess_assets_master_eoa_balances(master_eoa_balances)
        # END Bridging patch

        master_eoa_shortfalls = self._compute_shortfalls(
            balances=master_eoa_balances,
            thresholds=master_eoa_thresholds,
            topups=master_eoa_topups,
        )

        (
            master_eoa_critical_shortfalls,
            master_eoa_shortfalls,
        ) = self._split_critical_eoa_shortfalls(
            balances=master_eoa_balances, shortfalls=master_eoa_shortfalls
        )

        # Master Safe shortfall
        master_safe_thresholds = self._aggregate_as_master_safe_amounts(
            master_eoa_shortfalls,
            protocol_shortfalls,
            service_initial_shortfalls,
        )
        master_safe_topup = master_safe_thresholds
        master_safe_balances = ChainAmounts.add(
            self._get_master_safe_balances(master_safe_thresholds, service=service),
            self._aggregate_as_master_safe_amounts(excess_master_eoa_balances),
        )
        master_safe_shortfalls = self._compute_shortfalls(
            balances=master_safe_balances,
            thresholds=master_safe_thresholds,
            topups=master_safe_topup,
        )

        # Prepare output values
        protocol_bonded_assets = protocol_balances
        protocol_asset_requirements = protocol_thresholds
        refill_requirements = ChainAmounts.add(
            master_eoa_critical_shortfalls,
            master_safe_shortfalls,
        )
        total_requirements = ChainAmounts.add(  # TODO Review if this is correct
            master_eoa_critical_shortfalls,
            master_safe_thresholds,
        )
        balances = ChainAmounts.add(
            master_eoa_balances,
            master_safe_balances,
        )

        # Compute boolean flags
        is_refill_required = any(
            amount > 0
            for address in refill_requirements.values()
            for assets in address.values()
            for amount in assets.values()
        )

        allow_start_agent = True
        if any(
            MASTER_SAFE_PLACEHOLDER in addresses
            for addresses in refill_requirements.values()
        ) or any(
            amount > 0
            for address in master_eoa_critical_shortfalls.values()
            for assets in address.values()
            for amount in assets.values()
        ):
            allow_start_agent = False

        eoa_used = self._eoa_used(
            Chain(service.home_chain),
            master_eoa_balances,
            excess_master_eoa_balances,
            master_safe_thresholds,
        )

        return {
            "balances": balances.json,
            "bonded_assets": protocol_bonded_assets.json,
            "total_requirements": total_requirements.json,
            "refill_requirements": refill_requirements.json,
            "protocol_asset_requirements": protocol_asset_requirements.json,
            "is_refill_required": is_refill_required,
            "allow_start_agent": allow_start_agent,
            "agent_funding_requests": funding_requests.json,
            "agent_funding_requests_cooldown": funding_requests_cooldown,
            "agent_funding_in_progress": funding_in_progress,
        }, eoa_used

    @classmethod
    def _eoa_used(
        cls,
        chain: Chain,
        eoa_balances: ChainAmounts,
        excess_balances: ChainAmounts,
        master_safe_thresholds: ChainAmounts,
    ) -> t.Dict[str, int]:
        """Master EOA balance on `chain` that the requirements counted, per token."""
        chain_str = chain.value
        used: t.Dict[str, int] = defaultdict(int)
        for assets in eoa_balances.get(chain_str, {}).values():
            for asset, amount in assets.items():
                used[asset] += int(cls._eoa_retained(chain, asset, amount))
        safe_thresholds = master_safe_thresholds.get(chain_str, {})
        for safe, assets in excess_balances.get(chain_str, {}).items():
            for asset, excess in assets.items():
                threshold = int(safe_thresholds.get(safe, {}).get(asset, 0))
                used[asset] += min(int(excess), threshold)
        return dict(used)

    def destination_targets(self, service: Service) -> DestinationTargets:
        """Return the service's `DestinationTargets`.

        Folds the Master Safe and Master EOA entries of `refill_requirements`
        (placeholders included, so it also works before the Safe exists) into
        one target per token.
        """
        requirements, eoa_used = self._funding_requirements(service)
        refill_requirements = requirements["refill_requirements"]
        targets: t.Dict[str, int] = defaultdict(int)
        for assets in refill_requirements.get(service.home_chain, {}).values():
            for asset, amount in assets.items():
                targets[asset] += int(amount)
        return DestinationTargets(dict(targets), eoa_used)

    def fund_service_initial(self, service: Service, chain: Chain, retry: bool) -> None:
        """Send what is due of the initial funding on `chain`, and save what remains."""
        chain_data = service.chain_configs[chain.value].chain_data
        current = service.get_initial_funding_amounts()[chain.value]
        due = {}
        for address, assets in (chain_data.initial_funding_due or {}).items():
            if address in current:
                due[address] = assets
            else:
                self.logger.warning(
                    f"Initial funding of {service.service_config_id} on {chain.value}: "
                    f"{address} was replaced, so it doesn't get {assets}."
                )
        amounts = due
        if retry:
            # An earlier run may have stopped after a transfer, before it saved that.
            amounts = self._not_received(service, chain, due)
        unsent = self.fund_chain_amounts(ChainAmounts({chain.value: amounts})).get(
            chain.value, {}
        )
        chain_data.initial_funding_due = {
            address: {asset: due[address][asset] for asset in assets}
            for address, assets in unsent.items()
        } or None
        try:
            service.store_confirmed()
        except OSError:
            # The transfers went through, so the deployment goes on and saves again later.
            self.logger.exception(
                f"Sent the initial funding of {service.service_config_id} on "
                f"{chain.value}, but couldn't save what is still due of {due}: {unsent}."
            )
        if unsent:
            self.logger.error(
                f"Initial funding of {service.service_config_id} on {chain.value} is "
                f"incomplete; the next deployment sends the rest: {unsent}."
            )

    @staticmethod
    def _not_received(
        service: Service, chain: Chain, due: t.Dict[str, t.Dict[str, BigInt]]
    ) -> t.Dict[str, t.Dict[str, BigInt]]:
        """What the balances still lack of the amounts due."""
        ledger_api = make_chain_ledger_api(
            chain, rpc=service.chain_configs[chain.value].ledger_config.rpc
        )
        missing: t.Dict[str, t.Dict[str, BigInt]] = {}
        for address, assets in due.items():
            for asset, amount in assets.items():
                balance = get_asset_balance(
                    ledger_api=ledger_api, asset_address=asset, address=address
                )
                if balance < amount:
                    missing.setdefault(address, {})[asset] = BigInt(amount - balance)
        return missing

    def compute_service_initial_shortfalls(self, service: Service) -> ChainAmounts:
        """Compute service initial shortfalls"""
        initial_funding_amounts = service.get_initial_funding_amounts()
        service_balances = service.get_balances()
        return self._compute_shortfalls(
            balances=service_balances,
            thresholds=initial_funding_amounts,
            topups=initial_funding_amounts,
        )

    def topup_service_initial(self, service: Service) -> None:
        """Fund service enough to reach initial funding amounts"""
        service_initial_shortfalls = self.compute_service_initial_shortfalls(service)
        self.fund_chain_amounts(service_initial_shortfalls)

    def fund_chain_amounts(self, amounts: ChainAmounts) -> ChainAmounts:
        """Fund chain amounts; returns the positive ones that were not sent."""
        unsent = ChainAmounts()
        for chain_str, addresses in amounts.items():
            chain = Chain(chain_str)
            wallet = self.wallet_manager.load(chain.ledger_type)
            transfers: t.List[Transfer] = []
            for address, assets in addresses.items():
                for asset, amount in assets.items():
                    if amount <= 0:
                        self.logger.warning(
                            f"[FUNDING MANAGER] Skipping non-positive amount {amount} "
                            f"for {asset} to {address} on {chain.value}"
                        )
                        continue

                    self.logger.info(
                        f"[FUNDING MANAGER] Funding {amount} of {asset} to {address} on chain {chain.value} from Master Safe {wallet.safes.get(chain, 'N/A')}"
                    )
                    transfers.append(Transfer(to=address, asset=asset, amount=amount))

            if not transfers:
                continue

            # All transfers of a chain land in one MultiSend Safe tx.
            result = wallet.transfer_batch(chain=chain, transfers=transfers)
            sent = {(to.lower(), asset.lower()) for to, asset, _ in result.sent}
            for to, asset, amount in transfers:
                if (to.lower(), asset.lower()) not in sent:
                    unsent.setdefault(chain_str, {}).setdefault(to, {})[asset] = amount
        return unsent

    def _settle_initial_funding(
        self,
        service: Service,
        chain: str,
        amounts: t.Dict[str, t.Dict[str, int]],
        unsent: t.Dict[str, t.Dict[str, int]],
    ) -> None:
        """Save that a payment on request also covered what was due of the initial funding."""
        sent = {
            address: {
                asset: amount
                for asset, amount in assets.items()
                if asset not in unsent.get(address, {})
            }
            for address, assets in amounts.items()
        }
        try:
            # Loaded again: a deployment may have changed the service during the transfer.
            current = Service.load(service.path)
            if not current.chain_configs[chain].chain_data.initial_funding_due:
                return
            current.settle_initial_funding(chain, sent)
            current.store_confirmed()
        except Exception:  # pylint: disable=broad-except
            # The transfer went through, so the payment must not be reported as failed.
            self.logger.exception(
                f"[FUNDING MANAGER] Sent {sent} to {service.service_config_id} on {chain}, "
                "but couldn't save that it is no longer due."
            )

    def fund_service(self, service: Service, amounts: ChainAmounts) -> None:
        """Fund service-related wallets."""
        service_config_id = service.service_config_id

        # Atomic, thread-safe get-and-set of the _funding_in_progress boolean.
        # This ensures only one funding operation per service at a time, and
        # any call to fund_service while a funding operation is in progress will
        # raise a FundingInProgressError (instead of blocking and piling up calls).
        with self._lock:
            if self._funding_in_progress.get(service_config_id, False):
                raise FundingInProgressError(
                    f"Funding already in progress for service {service_config_id}."
                )
            self._funding_in_progress[service_config_id] = True

        try:
            for chain_str, addresses in amounts.items():
                if chain_str not in service.chain_configs:
                    raise ValueError(
                        f"Failed to fund from Master Safe: Service {service_config_id} is not configured on {chain_str}."
                    )
                for address in addresses:
                    if not Web3.is_address(address):
                        raise ValueError(
                            f"Failed to fund from Master Safe: Address {address!r} is not a valid Ethereum address."
                        )
                    if (
                        address not in service.agent_addresses
                        and address
                        != service.chain_configs[chain_str].chain_data.multisig
                    ):
                        raise ValueError(
                            f"Failed to fund from Master Safe: Address {address} is not an agent EOA or service Safe for service {service.service_config_id}."
                        )

            incomplete: t.List[str] = []
            with self.master_eoa_lock:
                for chain_str, addresses in amounts.items():
                    not_sent = self.fund_chain_amounts(
                        ChainAmounts({chain_str: addresses})
                    )
                    if not_sent:
                        requested, missing = (
                            sum(
                                amount > 0
                                for a in wallets.values()
                                for amount in a.values()
                            )
                            for wallets in (addresses, not_sent[chain_str])
                        )
                        incomplete.append(
                            f"requested {requested} transfer(s), "
                            f"executed {requested - missing} on {chain_str}"
                        )
                        # Logged now, as the next chain may raise its own error.
                        self.logger.error(
                            f"Funding of {service.service_config_id} is incomplete: "
                            f"not sent: {not_sent.json}."
                        )
                    self._settle_initial_funding(
                        service, chain_str, addresses, not_sent.get(chain_str, {})
                    )
            if incomplete:
                raise ValueError(
                    f"Failed to fund from Master Safe: {'; '.join(incomplete)}."
                )
        finally:
            # Thread-safe cleanup: clear in-progress flag and set cooldown atomically
            with self._lock:
                self._funding_in_progress[service_config_id] = False
                self._funding_requests_cooldown_until[service_config_id] = (
                    time() + self.funding_requests_cooldown_seconds
                )

    def _run_logging_errors(
        self, task: t.Callable[[], t.Any], error_message: str
    ) -> None:
        """Run ``task``, logging its error from the worker thread.

        Logged here rather than where it is awaited: a job cancelled on
        re-login no longer awaits its running task, and the error of a future
        nobody awaits is dropped.
        """
        try:
            task()
        except Exception:  # pylint: disable=broad-except
            self.logger.exception(error_message)

    async def funding_job(
        self,
        service_manager: "ServiceManager",
        loop: t.Optional[asyncio.AbstractEventLoop] = None,
    ) -> None:
        """Start a background funding job."""
        loop = loop or asyncio.get_event_loop()
        # Never shut down here: that would wait on the event-loop thread for
        # running work (cancelling happens on every re-login), and the next
        # job reuses the executor.
        executor = self._job_executor
        tasks: t.Tuple[t.Tuple[int, t.Callable[[], t.Any], str], ...] = (
            (
                CLAIM_INTERVAL_SECONDS,
                service_manager.claim_all_on_chain_from_safe,
                "Error occurred while claiming rewards",
            ),
            (
                MASTER_EOA_FUNDING_INTERVAL_SECONDS,
                self.fund_master_eoa,
                "Error occurred while funding Master EOA",
            ),
            (
                RETIRED_STAKING_CHECK_INTERVAL_SECONDS,
                service_manager.unstake_services_on_retired_programs,
                "Error occurred while unstaking from retired staking programs",
            ),
        )
        last_run = [0.0] * len(tasks)
        while True:
            for index, (interval, task, error_message) in enumerate(tasks):
                if last_run[index] + interval < time():
                    await loop.run_in_executor(
                        executor, self._run_logging_errors, task, error_message
                    )
                    last_run[index] = time()

            await asyncio.sleep(60)

    # TODO Below this line - pending finish funding Job for Master EOA
    # TODO cache _resolve methods to avoid loading multiple times file.
    # TODO refactor: move protocol_ methods to protocol class, refactor to accomodate arbitrary owner and operators,
    # refactor to manage multiple chains with different master safes, etc.
