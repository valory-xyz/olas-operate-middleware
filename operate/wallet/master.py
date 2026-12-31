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

"""Master key implementation"""

import enum
import json
import threading
import traceback
import typing as t
from dataclasses import dataclass, field
from pathlib import Path

from aea.crypto.base import Crypto, LedgerApi
from aea.helpers.logging import setup_logger
from aea_ledger_ethereum.ethereum import EthereumApi, EthereumCrypto
from autonomy.chain.base import registry_contracts
from autonomy.chain.exceptions import ChainInteractionError, ChainTimeoutError
from autonomy.chain.tx import TxSettler
from cryptography.fernet import InvalidToken
from eth_account.datastructures import SignedSetCodeAuthorization
from eth_account.signers.local import LocalAccount
from web3 import Account, Web3
from web3.exceptions import TimeExhausted

from operate.constants import (
    CLEAR_DELEGATION_GAS_ESTIMATE_MULTIPLIER,
    CLEAR_DELEGATION_RETRIES,
    CLEAR_DELEGATION_TIMEOUT,
    MSG_SAFE_CREATED_TRANSFER_COMPLETED,
    MSG_SAFE_CREATED_TRANSFER_FAILED,
    MSG_SAFE_CREATION_FAILED,
    MSG_SAFE_EXISTS_AND_FUNDED,
    MSG_SAFE_EXISTS_TRANSFER_COMPLETED,
    MSG_SAFE_EXISTS_TRANSFER_FAILED,
    ON_CHAIN_INTERACT_RETRIES,
    ON_CHAIN_INTERACT_SLEEP,
    ON_CHAIN_INTERACT_TIMEOUT,
    ZERO_ADDRESS,
)
from operate.exceptions import (
    BackupOwnerCheckFailedError,
    BackupOwnerError,
    BackupOwnerInvalidError,
    BackupOwnerNotLinkedError,
    InsufficientFundsException,
    ReplyRefusedError,
)
from operate.ledger import (
    DEFAULT_GAS_ESTIMATE_MULTIPLIER,
    EOA_DRAIN_RETRY_GAS_MULTIPLIER_STEP,
    get_default_ledger_api,
    is_gas_spike_error,
    make_chain_ledger_api,
    update_tx_with_gas_estimate,
    update_tx_with_gas_pricing,
)
from operate.ledger.profiles import (
    CONTRACTS,
    DEFAULT_EOA_TOPUPS,
    DUST,
    erc20_tokens_excluding_native_face,
    format_asset_amount,
)
from operate.operate_types import Chain, EncryptedData, LedgerType
from operate.redaction import PRIVATE_KEY_KIND, register_held_value
from operate.resource import LocalResource
from operate.serialization import BigInt
from operate.utils import create_backup, same_address, subtract_dicts
from operate.utils.gas import wrap_gas_spike_as_insufficient_funds
from operate.utils.gnosis import (
    BatchResult,
    Transfer,
    add_owner,
    check_owners,
)
from operate.utils.gnosis import create_safe as create_gnosis_safe
from operate.utils.gnosis import (
    estimate_transfer_tx_fee,
    gas_fees_spent_in_tx,
    get_asset_balance,
    get_assets_balances,
    get_owners,
    read_pearl_wallet_owners,
    remove_owner,
    settled_tx_hash,
    swap_owner,
)
from operate.utils.gnosis import transfer as transfer_from_safe
from operate.utils.gnosis import (
    transfer_batch_from_safe,
    transfer_erc20_from_safe,
)
from operate.utils.safe_address import expected_pearl_wallet, pearl_wallet_salt

logger = setup_logger(name="master_wallet")


def _shared_backup_owner(
    master_eoa: str, safe_owners: t.Sequence[t.Sequence[str]]
) -> t.Optional[str]:
    """The backup owner of every Safe, when each is owned by the Master EOA and that one owner."""
    backup_owners = set()
    for owners in safe_owners:
        non_master_owners = [owner for owner in owners if owner != master_eoa]
        if master_eoa not in owners or len(non_master_owners) != 1:
            return None
        backup_owners.add(non_master_owners[0])
    return backup_owners.pop() if len(backup_owners) == 1 else None


class CreateSafeStatus(str, enum.Enum):
    """Outcome of creating (or reusing) a Master Safe and funding it."""

    SAFE_CREATED_TRANSFER_COMPLETED = "SAFE_CREATED_TRANSFER_COMPLETED"
    SAFE_CREATED_TRANSFER_FAILED = "SAFE_CREATED_TRANSFER_FAILED"
    SAFE_EXISTS_TRANSFER_COMPLETED = "SAFE_EXISTS_TRANSFER_COMPLETED"
    SAFE_EXISTS_TRANSFER_FAILED = "SAFE_EXISTS_TRANSFER_FAILED"
    SAFE_CREATION_FAILED = "SAFE_CREATION_FAILED"
    SAFE_EXISTS_ALREADY_FUNDED = "SAFE_EXISTS_ALREADY_FUNDED"

    def __str__(self) -> str:
        """__str__"""
        return self.value


class CreateSafeResult(t.TypedDict):
    """What `create_safe_and_transfer_excess` returns (the POST /api/wallet/safe body)."""

    status: CreateSafeStatus
    safe: t.Optional[str]
    create_tx: t.Optional[str]
    transfer_txs: t.Dict[str, str]
    transfer_errors: t.Dict[str, str]
    message: str


class DrainResult(t.NamedTuple):
    """What a drain moved, as amount per asset, and the assets it couldn't move."""

    moved: t.Dict[str, int]
    left: t.List[str]


class MasterWallet(LocalResource):
    """Master wallet."""

    path: Path
    address: str
    safes: t.Dict[Chain, str]
    safe_chains: t.List[Chain]
    ledger_type: LedgerType
    safe_nonce: t.Optional[int] = None

    _key: str
    _crypto: t.Optional[Crypto] = None
    _password: t.Optional[str] = None
    _crypto_cls: t.Type[Crypto]

    @property
    def password(self) -> str:
        """Password string."""
        if self._password is None:
            raise ValueError("Password not set.")
        return self._password

    @password.setter
    def password(self, value: str) -> None:
        """Set password value."""
        self._password = value

    @property
    def crypto(self) -> Crypto:
        """Load crypto object."""
        if self._crypto is None:
            self._crypto = self._crypto_cls(self.path / self._key, self.password)
            register_held_value(self._crypto.private_key, PRIVATE_KEY_KIND)
        return self._crypto

    @property
    def key_path(self) -> Path:
        """Key path."""
        return self.path / self._key

    @classmethod
    def mnemonic_filename(cls) -> str:
        """Return deterministic mnemonic filename per ledger type."""
        return f"{cls.ledger_type.value.lower()}.mnemonic.json"

    @property
    def mnemonic_path(self) -> Path:
        """Mnemonic path."""
        return self.path / self.__class__.mnemonic_filename()

    @staticmethod
    def ledger_api(
        chain: Chain,
        rpc: t.Optional[str] = None,
    ) -> LedgerApi:
        """Get ledger api object."""
        if not rpc:
            return get_default_ledger_api(chain=chain)
        return make_chain_ledger_api(chain=chain, rpc=rpc)

    def transfer(  # pylint: disable=too-many-arguments
        self,
        to: str,
        amount: int,
        chain: Chain,
        asset: str = ZERO_ADDRESS,
        from_safe: bool = True,
        rpc: t.Optional[str] = None,
    ) -> t.Optional[str]:
        """Transfer funds to the given account."""
        raise NotImplementedError()

    def transfer_from_safe_then_eoa(
        self,
        to: str,
        amount: int,
        chain: Chain,
        asset: str = ZERO_ADDRESS,
        rpc: t.Optional[str] = None,
    ) -> t.List[str]:
        """Transfer assets to the given account using Safe balance first, and EOA balance for leftover."""
        raise NotImplementedError()

    def transfer_batch(
        self,
        chain: Chain,
        transfers: t.List[Transfer],
        rpc: t.Optional[str] = None,
    ) -> BatchResult:
        """Transfer multiple (to, asset, amount) entries from the Master Safe in one tx."""
        raise NotImplementedError()

    def transfer_batch_from_safe_then_eoa(
        self,
        chain: Chain,
        transfers: t.List[Transfer],
        rpc: t.Optional[str] = None,
    ) -> t.List[str]:
        """Transfer assets using Safe balances first (one batched tx), and EOA balances for leftovers."""
        raise NotImplementedError()

    def drain(
        self,
        withdrawal_address: str,
        chain: Chain,
        from_safe: bool = True,
        rpc: t.Optional[str] = None,
    ) -> DrainResult:
        """Drain all erc20/native assets to the given account."""
        raise NotImplementedError()

    @classmethod
    def new(cls, password: str, path: Path) -> t.Tuple["MasterWallet", t.List[str]]:
        """Create a new master wallet."""
        raise NotImplementedError()

    def decrypt_mnemonic(self, password: str) -> t.Optional[t.List[str]]:
        """Retrieve the mnemonic"""
        raise NotImplementedError()

    def upgrade_mnemonic_encryption(self, password: str) -> None:
        """Re-encrypt the mnemonic file with the current password hasher's parameters."""
        raise NotImplementedError()

    def create_safe(
        self,
        chain: Chain,
        backup_owner: t.Optional[str] = None,
        rpc: t.Optional[str] = None,
    ) -> t.Optional[str]:
        """Create safe."""
        raise NotImplementedError()

    def update_backup_owner(
        self,
        chain: Chain,
        backup_owner: t.Optional[str] = None,
        rpc: t.Optional[str] = None,
    ) -> bool:
        """Update backup owner."""
        raise NotImplementedError()

    def is_password_valid(self, password: str) -> bool:
        """Verifies if the provided password is valid."""
        try:
            self._crypto_cls(self.path / self._key, password)
            return True
        except Exception:  # pylint: disable=broad-except
            return False

    def update_password(self, new_password: str) -> None:
        """Update password."""
        raise NotImplementedError()

    def is_mnemonic_valid(self, mnemonic: str) -> bool:
        """Is mnemonic valid."""
        raise NotImplementedError()

    def update_password_with_mnemonic(self, mnemonic: str, new_password: str) -> None:
        """Updates password using the mnemonic."""
        raise NotImplementedError()

    def get_balance(
        self,
        chain: Chain,
        asset: str = ZERO_ADDRESS,
        from_safe: bool = True,
        rpc: t.Optional[str] = None,
    ) -> BigInt:
        """Get wallet balance on a given chain.

        Args:
            chain: The chain to check balance on
            asset: Asset address (ZERO_ADDRESS for native token)
            from_safe: Whether to check Safe balance (True) or EOA balance (False)
            rpc: Optional custom RPC endpoint. If not provided, uses default RPC.

        Returns:
            Balance as BigInt
        """
        if from_safe:
            if chain not in self.safes:
                raise ValueError(f"Wallet does not have a Safe on chain {chain}.")

            address = self.safes[chain]
        else:
            address = self.address

        # Use custom RPC if provided, otherwise fall back to default
        ledger_api = (
            make_chain_ledger_api(chain, rpc) if rpc else get_default_ledger_api(chain)
        )

        return get_asset_balance(
            ledger_api=ledger_api,
            asset_address=asset,
            address=address,
        )

    # TODO move to resource.py if used in more resources similarly
    @property
    def extended_json(self) -> t.Dict:
        """Get JSON representation with extended information (e.g., safe owners)."""
        raise NotImplementedError

    @classmethod
    def migrate_format(cls, path: Path) -> bool:
        """Migrate the JSON file format if needed."""
        raise NotImplementedError


@dataclass
class EthereumMasterWallet(
    MasterWallet
):  # pylint: disable=too-many-instance-attributes
    """Master wallet manager."""

    path: Path
    address: str

    safes: t.Dict[Chain, str] = field(default_factory=dict)
    safe_chains: t.List[Chain] = field(default_factory=list)
    ledger_type: LedgerType = LedgerType.ETHEREUM
    safe_nonce: t.Optional[int] = None  # For cross-chain reusability
    canonical_backup_owner: t.Optional[str] = (
        None  # Canonical backup owner across all chains
    )

    _file = ledger_type.config_file
    _key = ledger_type.key_file
    _crypto_cls = EthereumCrypto
    # Wallets are loaded afresh per request, so the writers of the mnemonic file share a class-level lock.
    _mnemonic_file_lock = threading.Lock()

    def _pre_transfer_checks(
        self,
        to: str,
        amount: int,
        chain: Chain,
        from_safe: bool,
        asset: str = ZERO_ADDRESS,
    ) -> str:
        """Checks conditions before transfer. Returns the to address checksummed."""
        if amount <= 0:
            raise ValueError(
                "Transfer amount must be greater than zero, not transferring."
            )

        to = Web3().to_checksum_address(to)
        if from_safe and chain not in self.safes:
            raise ValueError(f"Wallet does not have a Safe on chain {chain}.")

        balance = self.get_balance(chain=chain, asset=asset, from_safe=from_safe)
        if balance < amount:
            source = "Master Safe" if from_safe else " Master EOA"
            source_address = self.safes[chain] if from_safe else self.address
            raise InsufficientFundsException(
                f"Cannot transfer {format_asset_amount(chain, asset, amount)} from {source} {source_address} to {to} on chain {chain.name}. "
                f"Balance: {format_asset_amount(chain, asset, balance)}. Missing: {format_asset_amount(chain, asset, amount - balance)}.",
                chain=chain.value,
            )

        return to

    def _drain_eoa_with_retry(
        self,
        to: str,
        chain: Chain,
        ledger_api: EthereumApi,
        balance: int,
    ) -> str:
        """Drain EOA to `to` with EIP-1559 gas spike retry logic.

        Re-estimates maxFeePerGas on each attempt and reserves a wider gas
        budget (multiplier incremented by EOA_DRAIN_RETRY_GAS_MULTIPLIER_STEP)
        after an RPC rejection.  This is a probabilistic mitigation — it
        narrows the race window between fee estimation and broadcast but
        cannot close it entirely.

        Raises immediately if the pre-estimate shows the balance cannot
        cover gas at the current multiplier.  Raises
        InsufficientFundsException after all retries are exhausted.
        """
        _max_retries: int = 3
        multiplier = DEFAULT_GAS_ESTIMATE_MULTIPLIER
        last_exc: t.Optional[Exception] = None
        for attempt in range(_max_retries):
            fresh_fee = estimate_transfer_tx_fee(
                chain=chain, sender_address=self.address, to=to
            )
            drain_amount = int(balance - fresh_fee * multiplier)
            if drain_amount <= 0:
                raise InsufficientFundsException(
                    f"Cannot drain EOA {self.address} on {chain.name}: "
                    f"balance {balance} insufficient to cover gas fee "
                    f"{fresh_fee} × {multiplier}.",
                    chain=chain.value,
                )

            def _build_drain_tx() -> t.Dict:  # noqa: B023  (consumed synchronously)
                """Build drain transaction with current amount.

                ``eth_estimateGas`` simulates the tx with the block gas limit
                when ``tx.gas`` is unset, so calling it directly on a
                value-bearing drain tx makes the RPC check
                ``balance >= value + maxFeePerGas * block_gas_limit`` —
                which always fails when ``value`` is near the full balance.
                Estimate against a value=0 copy first, then graft the
                resulting gas onto the real tx so the broadcast check uses
                the actual 21000 (mirrors ``gnosis.drain_eoa``).
                """
                tx = ledger_api.get_transfer_transaction(
                    sender_address=self.crypto.address,
                    destination_address=to,
                    amount=drain_amount,  # noqa: B023  # pylint: disable=cell-var-from-loop
                    tx_fee=0,
                    tx_nonce="0x",
                    chain_id=chain.id,
                    raise_on_try=True,
                )
                empty_tx = tx.copy()
                empty_tx["value"] = 0
                empty_tx = ledger_api.update_with_gas_estimate(
                    transaction=empty_tx,
                    raise_on_try=True,
                )
                tx["gas"] = empty_tx["gas"]
                return tx

            try:
                return settled_tx_hash(
                    TxSettler(
                        ledger_api=ledger_api,
                        crypto=self.crypto,
                        chain_type=chain,
                        timeout=ON_CHAIN_INTERACT_TIMEOUT,
                        retries=ON_CHAIN_INTERACT_RETRIES,
                        sleep=ON_CHAIN_INTERACT_SLEEP,
                        tx_builder=_build_drain_tx,
                    )
                )
            except (ValueError, ChainInteractionError) as exc:
                last_exc = exc
                if not is_gas_spike_error(str(exc)):
                    raise
                logger.warning(
                    "EOA drain attempt %d/%d failed (multiplier=%.2f): %s — retrying",
                    attempt + 1,
                    _max_retries,
                    multiplier,
                    exc,
                )
                multiplier += EOA_DRAIN_RETRY_GAS_MULTIPLIER_STEP

        raise InsufficientFundsException(
            f"Cannot drain EOA {self.address} on {chain.name}: "
            f"insufficient funds for gas after {_max_retries} attempts.",
            chain=chain.value,
        ) from last_exc

    def _transfer_from_eoa(
        self, to: str, amount: int, chain: Chain, rpc: t.Optional[str] = None
    ) -> str:
        """Transfer funds from EOA wallet.

        Raises InsufficientFundsException when the balance is too low to
        cover gas — either in drain mode (after exhausting retry attempts)
        or in normal mode (via ``_pre_transfer_checks`` / ``_check_balance``).
        """
        balance = self.get_balance(chain=chain, from_safe=False)
        tx_fee = estimate_transfer_tx_fee(
            chain=chain, sender_address=self.address, to=to
        )
        is_drain_mode = balance - tx_fee <= amount <= balance

        ledger_api = t.cast(EthereumApi, self.ledger_api(chain=chain, rpc=rpc))

        if is_drain_mode:
            to = Web3.to_checksum_address(to)
            return self._drain_eoa_with_retry(
                to=to, chain=chain, ledger_api=ledger_api, balance=balance
            )

        to = self._pre_transfer_checks(
            to=to, amount=amount, chain=chain, from_safe=False
        )

        def _build_tx() -> t.Dict:
            """Build transaction"""
            tx = ledger_api.get_transfer_transaction(
                sender_address=self.crypto.address,
                destination_address=to,
                amount=amount,
                tx_fee=0,
                tx_nonce="0x",
                chain_id=chain.id,
                raise_on_try=True,
            )
            return ledger_api.update_with_gas_estimate(
                transaction=tx,
                raise_on_try=True,
            )

        with wrap_gas_spike_as_insufficient_funds(
            chain.value,
            f"transfer from EOA on {chain.name}",
            ledger_api=ledger_api,
            signer_address=self.crypto.address,
        ):
            return settled_tx_hash(
                TxSettler(
                    ledger_api=ledger_api,
                    crypto=self.crypto,
                    chain_type=chain,
                    timeout=ON_CHAIN_INTERACT_TIMEOUT,
                    retries=ON_CHAIN_INTERACT_RETRIES,
                    sleep=ON_CHAIN_INTERACT_SLEEP,
                    tx_builder=_build_tx,
                )
            )

    def _transfer_from_safe(
        self, to: str, amount: int, chain: Chain, rpc: t.Optional[str] = None
    ) -> t.Optional[str]:
        """Transfer funds from safe wallet."""
        to = self._pre_transfer_checks(
            to=to, amount=amount, chain=chain, from_safe=True
        )

        return transfer_from_safe(
            ledger_api=self.ledger_api(chain=chain, rpc=rpc),
            crypto=self.crypto,
            safe=self.safes[chain],
            to=to,
            amount=amount,
        )

    def _transfer_erc20_from_safe(
        self,
        token: str,
        to: str,
        amount: int,
        chain: Chain,
        rpc: t.Optional[str] = None,
    ) -> t.Optional[str]:
        """Transfer erc20 from safe wallet."""
        to = self._pre_transfer_checks(
            to=to, amount=amount, chain=chain, from_safe=True, asset=token
        )

        return transfer_erc20_from_safe(
            ledger_api=self.ledger_api(chain=chain, rpc=rpc),
            crypto=self.crypto,
            token=token,
            safe=self.safes[chain],
            to=to,
            amount=amount,
        )

    def _transfer_erc20_from_eoa(
        self,
        token: str,
        to: str,
        amount: int,
        chain: Chain,
        rpc: t.Optional[str] = None,
    ) -> str:
        """Transfer erc20 from EOA wallet."""
        to = self._pre_transfer_checks(
            to=to, amount=amount, chain=chain, from_safe=False, asset=token
        )

        wallet_address = self.address
        ledger_api = t.cast(EthereumApi, self.ledger_api(chain=chain, rpc=rpc))

        def _build_transfer_tx() -> t.Dict:
            # TODO Backport to OpenAEA
            instance = registry_contracts.erc20.get_instance(
                ledger_api=ledger_api,
                contract_address=token,
            )
            tx = instance.functions.transfer(to, amount).build_transaction(
                {
                    "from": wallet_address,
                    "gas": 1,
                    "maxFeePerGas": 1,
                    "maxPriorityFeePerGas": 1,
                    "nonce": ledger_api.api.eth.get_transaction_count(wallet_address),
                }
            )
            update_tx_with_gas_pricing(tx, ledger_api)
            update_tx_with_gas_estimate(tx, ledger_api)
            return tx

        with wrap_gas_spike_as_insufficient_funds(
            chain.value,
            f"transfer ERC20 from EOA on {chain.name}",
            ledger_api=ledger_api,
            signer_address=self.crypto.address,
        ):
            return settled_tx_hash(
                TxSettler(
                    ledger_api=ledger_api,
                    crypto=self.crypto,
                    chain_type=chain,
                    timeout=ON_CHAIN_INTERACT_TIMEOUT,
                    retries=ON_CHAIN_INTERACT_RETRIES,
                    sleep=ON_CHAIN_INTERACT_SLEEP,
                    tx_builder=_build_transfer_tx,
                )
            )

    def transfer(  # pylint: disable=too-many-arguments
        self,
        to: str,
        amount: int,
        chain: Chain,
        asset: str = ZERO_ADDRESS,
        from_safe: bool = True,
        rpc: t.Optional[str] = None,
    ) -> t.Optional[str]:
        """Transfer funds to the given account."""
        if from_safe:
            if asset == ZERO_ADDRESS:
                return self._transfer_from_safe(
                    to=to,
                    amount=amount,
                    chain=chain,
                    rpc=rpc,
                )

            return self._transfer_erc20_from_safe(
                token=asset,
                to=to,
                amount=amount,
                chain=chain,
                rpc=rpc,
            )

        if asset == ZERO_ADDRESS:
            return self._transfer_from_eoa(
                to=to,
                amount=amount,
                chain=chain,
                rpc=rpc,
            )

        return self._transfer_erc20_from_eoa(
            token=asset,
            to=to,
            amount=amount,
            chain=chain,
            rpc=rpc,
        )

    def transfer_from_safe_then_eoa(
        self,
        to: str,
        amount: int,
        chain: Chain,
        asset: str = ZERO_ADDRESS,
        rpc: t.Optional[str] = None,
    ) -> t.List[str]:
        """
        Transfer assets to the given account using Safe balance first, and EOA balance for leftover.

        If asset is a zero address, transfer native currency.
        """
        safe_balance = self.get_balance(chain=chain, asset=asset, from_safe=True)
        eoa_balance = self.get_balance(chain=chain, asset=asset, from_safe=False)
        balance = safe_balance + eoa_balance
        if asset == ZERO_ADDRESS:
            # to account for gas fees burned in previous txs
            # in this case we will set the amount = eoa_balance below
            balance += DUST[chain]

        if balance < amount:
            raise InsufficientFundsException(
                f"Cannot transfer {format_asset_amount(chain, asset, amount)} to {to} on chain {chain.name}. "
                f"Balance of Master Safe {self.safes[chain]}: {format_asset_amount(chain, asset, safe_balance)}. "
                f"Balance of Master EOA {self.address}: {format_asset_amount(chain, asset, eoa_balance)}. "
                f"Missing: {format_asset_amount(chain, asset, amount - balance)}.",
                chain=chain.value,
            )

        tx_hashes = []
        from_safe_amount = min(safe_balance, amount)
        if from_safe_amount > 0:
            tx_hash = self.transfer(
                to=to,
                amount=from_safe_amount,
                chain=chain,
                asset=asset,
                from_safe=True,
                rpc=rpc,
            )
            if tx_hash:
                tx_hashes.append(tx_hash)
        amount -= from_safe_amount

        # Subtract gas fees from remaining amount if this was a native currency transfer
        if from_safe_amount > 0 and asset == ZERO_ADDRESS and tx_hash:
            amount -= gas_fees_spent_in_tx(
                ledger_api=self.ledger_api(chain=chain, rpc=rpc),
                tx_hash=tx_hash,
            )

        if amount > 0:
            eoa_balance = self.get_balance(chain=chain, asset=asset, from_safe=False)
            if asset == ZERO_ADDRESS and eoa_balance <= amount:
                # to make the internal function drain the EOA
                amount = eoa_balance

            tx_hash = self.transfer(
                to=to, amount=amount, chain=chain, asset=asset, from_safe=False, rpc=rpc
            )
            if tx_hash:
                tx_hashes.append(tx_hash)

        return tx_hashes

    def transfer_batch(
        self,
        chain: Chain,
        transfers: t.List[Transfer],
        rpc: t.Optional[str] = None,
    ) -> BatchResult:
        """Transfer multiple ``(to, asset, amount)`` entries from the Master Safe in one tx.

        Safe-only by design: EOA transfers cannot join a MultiSend batch.
        Entries are pre-filtered (non-positive amounts, per-asset over-balance,
        failing simulation) instead of failing the whole batch; the returned
        ``BatchResult.sent`` lists exactly the executed transfers — empty,
        with ``tx_hash is None``, when nothing survives the pre-filter.
        """
        if chain not in self.safes:
            raise ValueError(f"Wallet does not have a Safe on chain {chain}.")

        if not transfers:
            return BatchResult(tx_hash=None, sent=[])

        normalized = [
            Transfer(
                to=Web3.to_checksum_address(to),
                asset=Web3.to_checksum_address(asset),
                amount=int(amount),
            )
            for to, asset, amount in transfers
        ]
        return transfer_batch_from_safe(
            ledger_api=self.ledger_api(chain=chain, rpc=rpc),
            crypto=self.crypto,
            safe=self.safes[chain],
            multisend_address=CONTRACTS[chain]["multisend"],
            transfers=normalized,
        )

    def transfer_batch_from_safe_then_eoa(  # pylint: disable=too-many-locals
        self,
        chain: Chain,
        transfers: t.List[Transfer],
        rpc: t.Optional[str] = None,
    ) -> t.List[str]:
        """Transfer assets using Safe balances first, and EOA balances for leftovers.

        Batch-aware sibling of ``transfer_from_safe_then_eoa``: all Safe
        contributions are sent in a single MultiSend transaction; only the
        per-asset EOA shortfalls settle as individual transactions (a
        different signer cannot join the Safe batch).
        """
        transfers = [
            Transfer(to=to, asset=asset, amount=int(amount))
            for to, asset, amount in transfers
        ]
        # EOA shortfall legs execute in list order and every EOA tx pays
        # gas in native, so a native leg running first could drain the EOA
        # and leave later ERC20 legs unable to pay for gas. The stable sort
        # also makes the batch-gas deduction target (the first native
        # shortfall) deterministic.
        transfers.sort(key=lambda transfer: transfer.asset == ZERO_ADDRESS)

        # Aggregate per-asset funds check (mirrors transfer_from_safe_then_eoa).
        safe_balances: t.Dict[str, int] = {}
        eoa_balances: t.Dict[str, int] = {}
        required: t.Dict[str, int] = {}
        for _, asset, amount in transfers:
            if asset not in safe_balances:
                safe_balances[asset] = int(
                    self.get_balance(chain=chain, asset=asset, from_safe=True, rpc=rpc)
                )
                eoa_balances[asset] = int(
                    self.get_balance(chain=chain, asset=asset, from_safe=False, rpc=rpc)
                )
            required[asset] = required.get(asset, 0) + amount

        for asset, amount in required.items():
            balance = safe_balances[asset] + eoa_balances[asset]
            if asset == ZERO_ADDRESS:
                # to account for gas fees burned in previous txs
                balance += DUST[chain]
            if balance < amount:
                raise InsufficientFundsException(
                    f"Cannot transfer {format_asset_amount(chain, asset, amount)} on chain {chain.name}. "
                    f"Balance of Master Safe {self.safes[chain]}: {format_asset_amount(chain, asset, safe_balances[asset])}. "
                    f"Balance of Master EOA {self.address}: {format_asset_amount(chain, asset, eoa_balances[asset])}. "
                    f"Missing: {format_asset_amount(chain, asset, amount - balance)}.",
                    chain=chain.value,
                )

        # Split each entry into its Safe contribution and EOA shortfall.
        remaining_safe = dict(safe_balances)
        safe_leg: t.List[Transfer] = []
        shortfalls: t.List[Transfer] = []
        for to, asset, amount in transfers:
            from_safe_amount = min(remaining_safe[asset], amount)
            if from_safe_amount > 0:
                safe_leg.append(Transfer(to=to, asset=asset, amount=from_safe_amount))
                remaining_safe[asset] -= from_safe_amount
            if amount > from_safe_amount:
                shortfalls.append(
                    Transfer(to=to, asset=asset, amount=amount - from_safe_amount)
                )

        tx_hashes: t.List[str] = []
        if safe_leg:
            batch = self.transfer_batch(chain=chain, transfers=safe_leg, rpc=rpc)
            if batch.tx_hash is None or len(batch.sent) != len(safe_leg):
                # The aggregate funds check passed, so any pre-filtered
                # entry means a revert or a balance race — fail loudly
                # instead of silently skipping Safe transfers.
                raise RuntimeError(
                    f"Safe batch transfer on chain {chain.name} executed "
                    f"{len(batch.sent)} of {len(safe_leg)} due transfer(s) "
                    f"(tx={batch.tx_hash!r}); aborting before the EOA legs."
                )
            tx_hashes.append(batch.tx_hash)
            # The Master EOA paid the batch tx gas: deduct it once from the
            # first native shortfall (mirrors transfer_from_safe_then_eoa).
            gas_spent = gas_fees_spent_in_tx(
                ledger_api=self.ledger_api(chain=chain, rpc=rpc),
                tx_hash=batch.tx_hash,
            )
            for i, shortfall in enumerate(shortfalls):
                if shortfall.asset == ZERO_ADDRESS:
                    shortfalls[i] = shortfall._replace(
                        amount=shortfall.amount - gas_spent
                    )
                    break

        # EOA legs: one tx per remaining shortfall (different signer).
        for to, asset, amount in shortfalls:
            if asset == ZERO_ADDRESS and amount > 0:
                eoa_balance = int(
                    self.get_balance(chain=chain, asset=asset, from_safe=False, rpc=rpc)
                )
                # Cap at the EOA balance so _transfer_from_eoa enters drain
                # mode (balance - tx_fee <= amount <= balance) — provided the
                # balance does not change between this snapshot and the
                # re-fetch inside _transfer_from_eoa.
                amount = min(amount, eoa_balance)
            if amount <= 0:
                # consumed by the batch gas deduction, or the EOA is empty
                # (e.g. drained by a previous leg)
                logger.info(
                    "Skipping EOA leg for asset %s to %s on chain %s: "
                    "remaining amount %d is not positive.",
                    asset,
                    to,
                    chain,
                    amount,
                )
                continue
            tx_hash = self.transfer(
                to=to, amount=amount, chain=chain, asset=asset, from_safe=False, rpc=rpc
            )
            if tx_hash:
                tx_hashes.append(tx_hash)

        return tx_hashes

    def drain(
        self,
        withdrawal_address: str,
        chain: Chain,
        from_safe: bool = True,
        rpc: t.Optional[str] = None,
    ) -> DrainResult:
        """Drain all erc20/native assets to the given account.

        With ``from_safe=True`` all assets move in one batched Safe tx whose
        pre-filter may drop individual entries, and a failed batch raises.
        With ``from_safe=False`` assets move in per-asset EOA txs, native
        last; its amount includes the gas of its own transfer. Native that
        can't pay for that gas counts as neither moved nor left.
        """
        assets = erc20_tokens_excluding_native_face(chain) + [ZERO_ADDRESS]
        result = DrainResult(moved={}, left=[])
        balances: t.Dict[str, int] = {}
        for asset in assets:
            balance = self.get_balance(
                chain=chain, asset=asset, from_safe=from_safe, rpc=rpc
            )
            if balance > 0:
                balances[asset] = int(balance)

        if from_safe:
            # One MultiSend Safe tx for all assets. The batch pre-filter may
            # drop individual entries, so what actually moved is taken from
            # the batch's executed transfers instead of assumed.
            if not balances:
                return result
            batch = self.transfer_batch(
                chain=chain,
                transfers=[
                    Transfer(to=withdrawal_address, asset=asset, amount=balance)
                    for asset, balance in balances.items()
                ],
                rpc=rpc,
            )
            for _, asset, amount in batch.sent:
                result.moved[asset] = amount
            result.left.extend(asset for asset in balances if asset not in result.moved)
            return result

        for asset, balance in balances.items():
            try:
                if asset == ZERO_ADDRESS:
                    # Read again, as the ERC20 transfers paid their gas from it.
                    balance = int(
                        self.get_balance(
                            chain=chain, asset=asset, from_safe=False, rpc=rpc
                        )
                    )
                    fee = estimate_transfer_tx_fee(
                        chain=chain, sender_address=self.address, to=withdrawal_address
                    )
                    if balance <= fee * DEFAULT_GAS_ESTIMATE_MULTIPLIER:
                        logger.info(
                            f"{balance} native units on {chain} don't cover their own gas"
                        )
                        continue
                self.transfer(
                    to=withdrawal_address,
                    amount=balance,
                    chain=chain,
                    asset=asset,
                    from_safe=False,
                    rpc=rpc,
                )
                result.moved[asset] = balance
            except Exception as exc:  # pylint: disable=broad-except
                result.left.append(asset)
                logger.warning(
                    "Failed to transfer asset %s on chain %s: %s",
                    asset,
                    chain,
                    str(exc),
                )

        return result

    @classmethod
    def new(
        cls, password: str, path: Path
    ) -> t.Tuple["EthereumMasterWallet", t.List[str]]:
        """Create a new master wallet."""
        # Backport support on aea

        eoa_wallet_path = path / cls._key
        eoa_mnemonic_path = path / cls.mnemonic_filename()

        if eoa_wallet_path.exists():
            raise FileExistsError(f"Wallet file already exists at {eoa_wallet_path}.")

        if eoa_mnemonic_path.exists():
            raise FileExistsError(
                f"Mnemonic file already exists at {eoa_mnemonic_path}."
            )

        eoa_wallet_path.parent.mkdir(parents=True, exist_ok=True)

        # Store private key (Ethereum V3 keystore JSON) and encrypted mnemonic
        account = Account()
        account.enable_unaudited_hdwallet_features()
        crypto, mnemonic = account.create_with_mnemonic()
        register_held_value(crypto.key.hex(), PRIVATE_KEY_KIND)
        encrypted_mnemonic = EncryptedData.new(
            path=eoa_mnemonic_path, password=password, plaintext_bytes=mnemonic.encode()
        )
        encrypted_mnemonic.store()
        eoa_wallet_path.write_text(
            data=json.dumps(
                Account.encrypt(
                    private_key=crypto._private_key,  # pylint: disable=protected-access
                    password=password,
                ),
                indent=2,
            ),
            encoding="utf-8",
        )

        # Create wallet
        wallet = EthereumMasterWallet(path=path, address=crypto.address, safe_chains=[])
        wallet.store()
        wallet.password = password
        return wallet, mnemonic.split()

    @classmethod
    def import_from_mnemonic(
        cls, mnemonic: str, password: str, path: Path
    ) -> t.Tuple["EthereumMasterWallet", t.List[str]]:
        """Import a wallet from a BIP-39 mnemonic.

        SECURITY: The mnemonic and derived private key are never persisted beyond
        the encrypted keystore files.  The plain-text private key only exists in
        memory for the duration of this call.
        """
        eoa_wallet_path = path / cls._key
        eoa_mnemonic_path = path / cls.mnemonic_filename()

        if eoa_wallet_path.exists():
            raise FileExistsError(f"Wallet file already exists at {eoa_wallet_path}.")

        if eoa_mnemonic_path.exists():
            raise FileExistsError(
                f"Mnemonic file already exists at {eoa_mnemonic_path}."
            )

        eoa_wallet_path.parent.mkdir(parents=True, exist_ok=True)

        w3 = Web3()
        w3.eth.account.enable_unaudited_hdwallet_features()
        account = w3.eth.account.from_mnemonic(mnemonic)
        register_held_value(account.key.hex(), PRIVATE_KEY_KIND)

        encrypted_mnemonic = EncryptedData.new(
            path=eoa_mnemonic_path,
            password=password,
            plaintext_bytes=mnemonic.encode(),
        )
        encrypted_mnemonic.store()

        eoa_wallet_path.write_text(
            data=json.dumps(
                Account.encrypt(
                    private_key=account._private_key,  # pylint: disable=protected-access
                    password=password,
                ),
                indent=2,
            ),
            encoding="utf-8",
        )

        wallet = EthereumMasterWallet(
            path=path, address=account.address, safe_chains=[]
        )
        wallet.store()
        wallet.password = password
        return wallet, mnemonic.split()

    def decrypt_mnemonic(self, password: str) -> t.Optional[t.List[str]]:
        """Retrieve the mnemonic"""
        if not self.mnemonic_path.exists():
            return None

        encrypted_mnemonic = EncryptedData.load(self.mnemonic_path)
        mnemonic = encrypted_mnemonic.decrypt(password).decode("utf-8")
        return mnemonic.split()

    def update_password(self, new_password: str) -> None:
        """Updates password.

        Idempotent: if the keystore is already encrypted with ``new_password``,
        skip the keystore rewrite. The mnemonic blob is always reconciled —
        a previous run may have crashed between the keystore rewrite and the
        blob rewrite, so the idempotent path must still complete that step.
        Clearing ``self._crypto`` forces the next access to re-load with the
        new password.
        """
        old_password = self.password
        if self.is_password_valid(new_password):
            self._reencrypt_mnemonic(
                old_password=old_password, new_password=new_password
            )
            self._crypto = None
            self.password = new_password
            return

        create_backup(self.path / self._key)
        self._crypto = None
        (self.path / self._key).write_text(
            data=json.dumps(
                Account.encrypt(
                    private_key=self.crypto.private_key,  # pylint: disable=protected-access
                    password=new_password,
                ),
                indent=2,
            ),
            encoding="utf-8",
        )
        self._reencrypt_mnemonic(old_password=old_password, new_password=new_password)
        self.password = new_password

    def upgrade_mnemonic_encryption(self, password: str) -> None:
        """Re-encrypt the mnemonic file with the current hasher's parameters; a failure is logged, never raised."""
        with self._mnemonic_file_lock:
            try:
                if not self.mnemonic_path.exists():
                    return
                current = EncryptedData.load(self.mnemonic_path)
                if current.uses_current_params():
                    return
                try:
                    plaintext = current.decrypt(password)
                except InvalidToken:
                    self._log_mnemonic_out_of_sync()
                    return
                upgraded = EncryptedData.new(
                    path=self.mnemonic_path,
                    password=password,
                    plaintext_bytes=plaintext,
                )
                if upgraded.decrypt(password) != plaintext:
                    raise ValueError("The re-encrypted mnemonic does not match.")
                upgraded.store_confirmed()
            except Exception:  # pylint: disable=broad-except
                logger.error(
                    "Could not finish re-encrypting the mnemonic at %s.",
                    self.mnemonic_path,
                    exc_info=True,
                )

    def _log_mnemonic_out_of_sync(self) -> None:
        logger.warning(
            "Could not decrypt mnemonic at %s with the current password; "
            "leaving the blob untouched. Use the seed-phrase recovery "
            "flow to resync.",
            self.mnemonic_path,
        )

    def _reencrypt_mnemonic(self, *, old_password: str, new_password: str) -> None:
        """Re-encrypt the on-disk mnemonic blob with ``new_password``.

        Soft-fail for wrong-password only: if the blob can't be opened
        with ``old_password`` (a wedge state where the mnemonic was last
        encrypted with a different password than the keystore), log and
        continue so the rest of the password change still completes.
        Other failures (corrupted blob, OS errors) propagate.
        """
        with self._mnemonic_file_lock:
            if not self.mnemonic_path.exists():
                return
            try:
                plaintext = EncryptedData.load(self.mnemonic_path).decrypt(old_password)
            except InvalidToken:
                self._log_mnemonic_out_of_sync()
                return
            create_backup(self.mnemonic_path)
            EncryptedData.new(
                path=self.mnemonic_path,
                password=new_password,
                plaintext_bytes=plaintext,
            ).store()

    def is_mnemonic_valid(self, mnemonic: str) -> bool:
        """Verifies if the provided BIP-39 mnemonic is valid."""
        try:
            w3 = Web3()
            w3.eth.account.enable_unaudited_hdwallet_features()
            new_account = w3.eth.account.from_mnemonic(mnemonic)
            keystore_data = json.loads(
                Path(self.path / self._key).read_text(encoding="utf-8")
            )
            stored_address = keystore_data["address"].removeprefix("0x").lower()
            return stored_address == new_account.address.removeprefix("0x").lower()
        except Exception:  # pylint: disable=broad-except
            return False

    def update_password_with_mnemonic(self, mnemonic: str, new_password: str) -> None:
        """Updates password using the mnemonic."""
        if not self.is_mnemonic_valid(mnemonic):
            raise ValueError("The provided mnemonic is not valid")

        path = self.path / EthereumMasterWallet._key
        create_backup(path)

        w3 = Web3()
        w3.eth.account.enable_unaudited_hdwallet_features()
        crypto = Web3().eth.account.from_mnemonic(mnemonic)
        register_held_value(crypto.key.hex(), PRIVATE_KEY_KIND)
        (path).write_text(
            data=json.dumps(
                Account.encrypt(
                    private_key=crypto._private_key,  # pylint: disable=protected-access
                    password=new_password,
                ),
                indent=2,
            ),
            encoding="utf-8",
        )
        # Mnemonic recovery already has the plaintext in-hand — refresh the
        # blob unconditionally so the user-supplied phrase is what's stored
        # under the new password.
        with self._mnemonic_file_lock:
            if self.mnemonic_path.exists():
                create_backup(self.mnemonic_path)
            EncryptedData.new(
                path=self.mnemonic_path,
                password=new_password,
                plaintext_bytes=mnemonic.encode("utf-8"),
            ).store()
        self.password = new_password

    def create_safe(
        self,
        chain: Chain,
        backup_owner: t.Optional[str] = None,
        rpc: t.Optional[str] = None,
    ) -> t.Optional[str]:
        """Create safe."""
        tx_hash = None
        ledger_api = self.ledger_api(chain=chain, rpc=rpc)
        if self.safes is None:
            self.safes = {}

        # Prefer explicitly provided backup_owner; fall back to canonical
        effective_backup_owner = (
            backup_owner if backup_owner is not None else self.canonical_backup_owner
        )
        if chain not in self.safe_chains and chain not in self.safes:
            tx_hash, has_backup_owner = self._create_verified_safe(
                chain, ledger_api, effective_backup_owner
            )
            if has_backup_owner:
                return tx_hash

        if effective_backup_owner is not None:
            add_owner(
                ledger_api=ledger_api,
                crypto=self.crypto,
                safe=self.safes[chain],
                owner=effective_backup_owner,
            )

        return tx_hash

    def _create_verified_safe(
        self, chain: Chain, ledger_api: LedgerApi, backup_owner: t.Optional[str]
    ) -> t.Tuple[t.Optional[str], bool]:
        """Save the Safe at the expected address once its owners are checked, creating it if needed."""
        salt = self.safe_nonce
        if salt is None:
            salt = pearl_wallet_salt(self.address)
        expected = expected_pearl_wallet(chain, self.address, salt)
        master_only = [self.address]

        tx_hash = None
        allowed = [master_only]
        if ledger_api.api.eth.get_code(expected):
            logger.info(f"Safe {expected} already exists on {chain.value}.")
            if backup_owner is not None:
                allowed.append([self.address, backup_owner])
        else:
            safe, tx_hash = create_gnosis_safe(
                ledger_api=ledger_api, crypto=self.crypto, salt_nonce=salt
            )
            if not same_address(safe, expected):
                raise ReplyRefusedError(
                    f"The new Safe on {chain.value} is reported at {safe}, not at {expected}."
                )
        owners = get_owners(ledger_api=ledger_api, safe=expected)
        check_owners(chain, expected, owners, allowed)

        self.safe_nonce = salt
        self.safe_chains.append(chain)
        self.safes[chain] = expected
        self.store()
        return tx_hash, backup_owner is not None and len(owners) == 2

    def _owners_on(
        self, chain: Chain, ledger_api: t.Optional[LedgerApi] = None
    ) -> t.List[str]:
        """Owners of the Safe on `chain`; unexpected ones are logged."""
        return read_pearl_wallet_owners(
            ledger_api or self.ledger_api(chain=chain),
            chain,
            self.safes[chain],
            [self.address],
            self.canonical_backup_owner,
        )

    @staticmethod
    def _safe_creation_failed(chain: Chain, error: Exception) -> CreateSafeResult:
        """The result for a Safe that isn't ready to be funded."""
        logger.error(
            f"Safe on {chain.value} is not ready to be funded: {error}", exc_info=error
        )
        return {
            "status": CreateSafeStatus.SAFE_CREATION_FAILED,
            "safe": None,
            "create_tx": None,
            "transfer_txs": {},
            "transfer_errors": {},
            "message": MSG_SAFE_CREATION_FAILED,
        }

    def _lacks_backup_owner(self, chain: Chain, ledger_api: LedgerApi) -> bool:
        """Whether the Master EOA is the only owner of the Safe on `chain`."""
        owners = self._owners_on(chain, ledger_api)
        if not owners:
            raise RuntimeError(f"Read no owners for Safe {self.safes[chain]}.")
        return len(owners) == 1 and same_address(owners[0], self.address)

    def _missing_backup_owner(
        self, chain: Chain, ledger_api: LedgerApi, backup_owner: t.Optional[str]
    ) -> t.Optional[str]:
        """The backup owner that the saved Safe on `chain` still has to get, if any."""
        known = backup_owner or self.canonical_backup_owner
        if not known and len(self.safes) == 1:  # no other Safe can show one
            return None
        if not self._lacks_backup_owner(chain, ledger_api):
            return None
        if known:
            return known
        shared = _shared_backup_owner(
            Web3.to_checksum_address(self.address), self._safe_owners(without=chain)
        )
        if shared is None:
            logger.warning(
                f"Safe {self.safes[chain]} on {chain.value} stays without a backup "
                "owner: none is linked, and the other Safes don't share one."
            )
        return shared

    def create_safe_and_transfer_excess(  # pylint: disable=too-many-locals,too-many-statements
        self,
        chain: Chain,
        backup_owner: t.Optional[str] = None,
        initial_funds: t.Optional[t.Dict[str, int]] = None,
    ) -> CreateSafeResult:
        """Ensure the Master Safe exists on `chain`, then fund it from the Master EOA.

        With `initial_funds` unset, every Master EOA asset above
        DEFAULT_EOA_TOPUPS moves to the Safe. Otherwise the Safe is topped up
        to `initial_funds`.
        """
        ledger_api = self.ledger_api(chain=chain)
        create_tx = None

        is_incomplete = self.safes is None or chain not in self.safes
        if not is_incomplete:
            # An earlier run may have stopped before it added the backup owner.
            try:
                missing = self._missing_backup_owner(chain, ledger_api, backup_owner)
            except BackupOwnerError:
                raise
            except Exception as e:  # pylint: disable=broad-except
                return self._safe_creation_failed(chain, e)
            if missing is not None:
                is_incomplete, backup_owner = True, missing
        if is_incomplete:
            # Outside the try below: a refused backup owner is not a failed creation.
            backup_owner = self.resolve_new_safe_backup_owner(backup_owner)
            try:
                create_tx = self.create_safe(chain=chain, backup_owner=backup_owner)
            except Exception as e:  # pylint: disable=broad-except
                return self._safe_creation_failed(chain, e)
        safe_address = self.safes[chain]

        # A default nonzero balance might be required on the Safe after creation.
        # This is possibly required to estimate gas in protocol transactions.
        if initial_funds is None:
            asset_addresses = {ZERO_ADDRESS, *erc20_tokens_excluding_native_face(chain)}
            master_eoa_balances = get_assets_balances(
                ledger_api=ledger_api,
                addresses={self.address},
                asset_addresses=asset_addresses,
                raise_on_invalid_address=False,
            )[self.address]
            funds = subtract_dicts(master_eoa_balances, DEFAULT_EOA_TOPUPS[chain])
        else:
            safe_balances = get_assets_balances(
                ledger_api=ledger_api,
                addresses={safe_address},
                asset_addresses=set(initial_funds.keys()) | {ZERO_ADDRESS},
                raise_on_invalid_address=False,
            )[safe_address]
            funds = subtract_dicts(initial_funds, safe_balances)

        transfer_txs: t.Dict[str, str] = {}
        transfer_errors: t.Dict[str, str] = {}
        for asset, amount in funds.items():
            if amount <= 0:
                continue
            try:
                transfer_txs[asset] = self.transfer(
                    to=safe_address,
                    amount=int(amount),
                    chain=chain,
                    asset=asset,
                    from_safe=False,
                )
            except Exception as e:  # pylint: disable=broad-except
                logger.error(f"Safe funding failed: {e}\n{traceback.format_exc()}")
                transfer_errors[asset] = str(e)

        if create_tx:
            if transfer_errors:
                status = CreateSafeStatus.SAFE_CREATED_TRANSFER_FAILED
                message = MSG_SAFE_CREATED_TRANSFER_FAILED
            else:  # If there are no transfer_txs, the Safe is sufficiently funded.
                status = CreateSafeStatus.SAFE_CREATED_TRANSFER_COMPLETED
                message = MSG_SAFE_CREATED_TRANSFER_COMPLETED
        elif transfer_txs:
            if transfer_errors:
                status = CreateSafeStatus.SAFE_EXISTS_TRANSFER_FAILED
                message = MSG_SAFE_EXISTS_TRANSFER_FAILED
            else:
                status = CreateSafeStatus.SAFE_EXISTS_TRANSFER_COMPLETED
                message = MSG_SAFE_EXISTS_TRANSFER_COMPLETED
        else:
            status = CreateSafeStatus.SAFE_EXISTS_ALREADY_FUNDED
            message = MSG_SAFE_EXISTS_AND_FUNDED

        return {
            "status": status,
            "safe": safe_address,
            "create_tx": create_tx,
            "transfer_txs": transfer_txs,
            "transfer_errors": transfer_errors,
            "message": message,
        }

    @property
    def _account(self) -> LocalAccount:
        """The Master EOA signer; key access stays inside the wallet class."""
        return t.cast(LocalAccount, self.crypto.entity)

    def sign_typed_data(self, full_message: t.Dict[str, t.Any]) -> str:
        """Sign EIP-712 typed data with the Master EOA key."""
        return self._account.sign_typed_data(
            full_message=full_message
        ).signature.to_0x_hex()

    def sign_authorization(
        self, chain: Chain, address: str, nonce: int
    ) -> SignedSetCodeAuthorization:
        """Sign an EIP-7702 authorization bound to `chain`.

        Never chain id 0: such an authorization is valid on every chain,
        including the user's operating chains.
        """
        if not chain.id:
            raise ValueError("EIP-7702 authorizations must be bound to a chain id.")
        return self._account.sign_authorization(
            {"chainId": chain.id, "address": address, "nonce": nonce}
        )

    def unsafe_sign_hash(self, message_hash: bytes) -> str:
        """Sign a raw 32-byte hash with no EIP-191 prefix.

        Only for hashes whose verifier recovers without a prefix, such as
        the ERC-4337 userOpHash checked by Simple7702Account.
        """
        return self._account.unsafe_sign_hash(message_hash).signature.to_0x_hex()

    def clear_delegation(self, chain: Chain) -> str:
        """Reset the Master EOA's EIP-7702 delegation on `chain` to no code.

        Sent as a self-sponsored type-4 transaction: an empty self-call whose
        authorization (nonce = tx nonce + 1) points at address(0). It cannot
        be a UserOperation, because the authorization is applied before
        execution and the account would have no code left to validate it.
        """
        ledger_api = t.cast(EthereumApi, self.ledger_api(chain=chain))

        def _build_tx() -> t.Dict:
            # TxSettler calls this again after nonce errors, so the
            # authorization is re-signed against the fresh nonce each time.
            # Gas is left to TxSettler, which estimates with the real `from`:
            # a fallback sender would estimate a different transaction.
            nonce = ledger_api.api.eth.get_transaction_count(self.address)
            authorization = self.sign_authorization(
                chain=chain, address=ZERO_ADDRESS, nonce=nonce + 1
            )
            return {
                "chainId": chain.id,
                "from": self.address,
                "to": self.address,
                "value": 0,
                "data": "0x",
                "nonce": nonce,
                "authorizationList": [authorization],
            }

        with wrap_gas_spike_as_insufficient_funds(
            chain.value,
            f"EIP-7702 delegation clearing on {chain.name}",
            ledger_api=ledger_api,
            signer_address=self.address,
        ):
            settler = TxSettler(
                ledger_api=ledger_api,
                crypto=self.crypto,
                chain_type=chain,
                timeout=CLEAR_DELEGATION_TIMEOUT,
                retries=CLEAR_DELEGATION_RETRIES,
                sleep=ON_CHAIN_INTERACT_SLEEP,
                gas_estimate_multiplier=CLEAR_DELEGATION_GAS_ESTIMATE_MULTIPLIER,
                tx_builder=_build_tx,
            ).transact()
            try:
                settler.settle()
            except (TimeExhausted, ChainTimeoutError):
                # Not mined within the short timeout (e.g. Ethereum blocks):
                # the caller confirms the clearing on-chain later.
                logger.warning(
                    f"Delegation clearing {settler.tx_hash} on {chain.name} "
                    "not mined yet."
                )
            return t.cast(str, settler.tx_hash)

    def update_backup_owner(
        self,
        chain: Chain,
        backup_owner: t.Optional[str] = None,
        rpc: t.Optional[str] = None,
    ) -> bool:
        """Adds a backup owner if not present, or updates it by the provided backup owner. Setting a None backup owner will remove the current one, if any."""
        ledger_api = self.ledger_api(chain=chain, rpc=rpc)
        if chain not in self.safes:
            raise ValueError(f"Wallet does not have a Safe on chain {chain}.")
        safe = t.cast(str, self.safes[chain])
        owners = self._owners_on(chain, ledger_api)

        if len(owners) > 2:
            raise RuntimeError(
                f"Safe {safe} on chain {chain} has more than 2 owners: {owners}."
            )

        if backup_owner == safe:
            raise ValueError("The Safe address cannot be set as the Safe backup owner.")

        if backup_owner == self.address:
            raise ValueError(
                "The master wallet cannot be set as the Safe backup owner."
            )

        if self.address not in owners:
            return False

        owners.remove(self.address)
        old_backup_owner = owners[0] if owners else None

        if old_backup_owner == backup_owner:
            return False

        if not old_backup_owner and backup_owner:
            add_owner(
                ledger_api=ledger_api,
                safe=safe,
                owner=backup_owner,
                crypto=self.crypto,
            )
            return True
        if old_backup_owner and not backup_owner:
            remove_owner(
                ledger_api=ledger_api,
                safe=safe,
                owner=old_backup_owner,
                crypto=self.crypto,
                threshold=1,
            )
            return True
        if old_backup_owner and backup_owner:
            swap_owner(
                ledger_api=ledger_api,
                safe=safe,
                old_owner=old_backup_owner,
                new_owner=backup_owner,
                crypto=self.crypto,
            )
            return True

        return False  # pragma: no cover

    def sync_backup_owner(self) -> t.Dict:
        """Sync the canonical backup owner to all chains that diverge from it.

        Only updates chains whose current on-chain backup owner differs from
        ``self.canonical_backup_owner``.  Chains without a Safe are skipped.

        Returns a dict with keys:
            - ``canonical_backup_owner`` (str): the canonical address used.
            - ``results`` (list): per-chain result dicts.
            - ``all_succeeded`` (bool): True when every attempted update succeeded.
        """
        if not self.canonical_backup_owner:
            raise ValueError("No canonical backup owner is set.")

        results = []
        all_succeeded = True
        for chain in self.safes:
            owners = self._owners_on(chain)
            current_owners = [o for o in owners if o != self.address]

            if self.canonical_backup_owner in current_owners:
                results.append(
                    {
                        "chain": chain.value,
                        "updated": False,
                        "message": "Already in sync",
                    }
                )
                continue

            try:
                self.update_backup_owner(
                    chain=chain,
                    backup_owner=self.canonical_backup_owner,
                )
                results.append(
                    {
                        "chain": chain.value,
                        "updated": True,
                        "message": "Synced successfully",
                    }
                )
            except Exception as exc:  # pylint: disable=broad-except
                results.append(
                    {
                        "chain": chain.value,
                        "updated": False,
                        "message": f"Failed: {exc}",
                    }
                )
                all_succeeded = False

        return {
            "canonical_backup_owner": self.canonical_backup_owner,
            "results": results,
            "all_succeeded": all_succeeded,
        }

    def checked_backup_owner(self, backup_owner: str) -> str:
        """Return `backup_owner` checksummed; raise if it cannot back a Safe."""
        if not Web3.is_address(backup_owner):
            raise BackupOwnerInvalidError(f"Not an address: {backup_owner!r}.")
        checksummed = Web3.to_checksum_address(backup_owner)
        if checksummed == Web3.to_checksum_address(self.address):
            raise BackupOwnerInvalidError("The Master EOA cannot be a backup owner.")
        return checksummed

    def _safe_owners(self, without: t.Optional[Chain] = None) -> t.List[t.List[str]]:
        """Checksummed owners of each Safe but the one on `without`; raise if any cannot be read."""
        safe_owners = []
        for chain, safe in (self.safes or {}).items():
            if chain == without:
                continue
            try:
                owners = [
                    Web3.to_checksum_address(owner) for owner in self._owners_on(chain)
                ]
            except Exception as e:  # pylint: disable=broad-except
                raise BackupOwnerCheckFailedError(
                    f"Cannot read the owners of Safe {safe} on {chain.value}: {e}"
                ) from e
            if not owners:  # get_owners returns [] when the read finds none
                raise BackupOwnerCheckFailedError(
                    f"Read no owners for Safe {safe} on {chain.value}."
                )
            safe_owners.append(owners)
        return safe_owners

    def resolve_new_safe_backup_owner(self, backup_owner: t.Optional[str]) -> str:
        """Backup owner a new Safe must get; raises BackupOwnerError."""
        requested = (
            None if backup_owner is None else self.checked_backup_owner(backup_owner)
        )
        if self.canonical_backup_owner is not None:
            linked = self.checked_backup_owner(self.canonical_backup_owner)
            if requested in (None, linked):
                return linked
            raise BackupOwnerNotLinkedError(f"{requested} is not the linked {linked}.")

        safe_owners = self._safe_owners()
        if requested is not None:
            if any(requested in owners for owners in safe_owners):
                return requested
            raise BackupOwnerNotLinkedError(f"{requested} is on no existing Safe.")
        shared = _shared_backup_owner(
            Web3.to_checksum_address(self.address), safe_owners
        )
        if shared is None:
            raise BackupOwnerNotLinkedError(
                f"No linked backup owner and no single shared one: {safe_owners}."
            )
        return shared

    def backup_owner_status(self) -> t.Dict:
        """Return per-chain backup owner status relative to the canonical value.

        Returns a dict with keys:
            - ``canonical_backup_owner`` (str | None)
            - ``all_chains_synced`` (bool): True when every Safe's backup matches
              the canonical.
            - ``any_backup_missing`` (bool): True when at least one Safe has no
              backup owner at all (on-chain owners list has no entry besides the
              master EOA).
            - ``existing_backup_on_any_chain`` (bool): True when at least one Safe
              has any backup owner set on-chain, even if ``canonical_backup_owner``
              is not yet set.  Lets the frontend distinguish "never had a backup"
              from "had one but canonical not yet assigned".
            - ``chains`` (list): per-chain status dicts, each with ``is_synced``.
            - ``chains_without_safe`` (list): chain values for chains in
              ``safe_chains`` that don't have a safe address yet.
        """
        chains_status = []
        chains_without_safe = []
        all_chains_synced = True
        any_backup_missing = False
        existing_backup_on_any_chain = False

        for chain in self.safe_chains:
            if chain not in self.safes:
                chains_without_safe.append(chain.value)
                continue

            safe = self.safes[chain]
            owners = self._owners_on(chain)
            backup_owners = [o for o in owners if o != self.address]
            current_backup = backup_owners[0] if backup_owners else None

            is_synced = self.canonical_backup_owner in backup_owners
            if not is_synced:
                all_chains_synced = False
            if not backup_owners:
                any_backup_missing = True
            else:
                existing_backup_on_any_chain = True

            chains_status.append(
                {
                    "chain": chain.value,
                    "safe": safe,
                    "current_backup_owner": current_backup,
                    "is_synced": is_synced,
                }
            )

        return {
            "canonical_backup_owner": self.canonical_backup_owner,
            "all_chains_synced": all_chains_synced,
            "any_backup_missing": any_backup_missing,
            "existing_backup_on_any_chain": existing_backup_on_any_chain,
            "chains": chains_status,
            "chains_without_safe": chains_without_safe,
        }

    @property
    def extended_json(self) -> t.Dict:
        """Get JSON representation with extended information (e.g., safe owners)."""
        wallet_json = self.json

        balances: t.Dict[str, t.Dict[str, t.Dict[str, BigInt]]] = {}
        owner_sets = set()
        for chain, safe in self.safes.items():
            chain_str = chain.value
            owners = self._owners_on(chain)

            if self.address in owners:
                owners.remove(self.address)

            balances[chain_str] = {self.address: {}, safe: {}}

            assets = erc20_tokens_excluding_native_face(chain) + [ZERO_ADDRESS]
            for asset in assets:
                balances[chain_str][self.address][asset] = str(
                    self.get_balance(chain=chain, asset=asset, from_safe=False)
                )
                balances[chain_str][safe][asset] = str(
                    self.get_balance(chain=chain, asset=asset, from_safe=True)
                )
            wallet_json["safes"][chain_str] = {
                safe: {
                    "backup_owners": owners,
                    "balances": balances[chain_str][safe],
                }
            }
            owner_sets.add(frozenset(owners))

        wallet_json["balances"] = balances
        wallet_json["extended_json"] = True
        wallet_json["all_safes_have_backup_owner"] = all(
            len(owners) > 0 for owners in owner_sets
        )
        wallet_json["consistent_safe_address"] = len(set(self.safes.values())) == 1
        wallet_json["consistent_backup_owner"] = len(owner_sets) == 1
        wallet_json["consistent_backup_owner_count"] = all(
            len(owner) == 1 for owner in owner_sets
        )
        return wallet_json

    @classmethod
    def load(cls, path: Path) -> "EthereumMasterWallet":
        """Load master wallet."""
        # TODO: This is a complex way to read the 'safes' dictionary.
        # The reason for that is that wallet.safes[chain] would fail
        # (for example in service manager) when passed a ChainType key.

        raw_ethereum_wallet = t.cast(EthereumMasterWallet, super().load(path))  # type: ignore
        safes = {}
        for chain, safe_address in raw_ethereum_wallet.safes.items():
            safes[Chain(chain)] = safe_address

        raw_ethereum_wallet.safes = safes
        return raw_ethereum_wallet

    @classmethod
    def _infer_canonical_backup_owner(cls, data: t.Dict) -> t.Optional[str]:
        """Infer a shared backup owner when every Safe matches the same topology."""
        safe_owners = [
            read_pearl_wallet_owners(
                get_default_ledger_api(chain=Chain(chain)),
                Chain(chain),
                safe,
                [data["address"]],
                None,
            )
            for chain, safe in data["safes"].items()
        ]
        return _shared_backup_owner(data["address"], safe_owners)

    @classmethod
    def migrate_format(cls, path: Path) -> bool:
        """Migrate the JSON file format if needed."""
        wallet_path = path / cls._file
        with open(wallet_path, "r", encoding="utf-8") as file:
            data = json.load(file)

        migrated = False
        if "safes" not in data:
            safes = {}
            for chain in data["safe_chains"]:
                safes[chain] = data["safe"]
            data.pop("safe")
            data["safes"] = safes
            migrated = True

        old_to_new_chains = [
            "ethereum",
            "goerli",
            "gnosis",
            "solana",
            "optimism",
            "base",
            "mode",
        ]
        safe_chains = []
        for chain in data["safe_chains"]:
            if isinstance(chain, int):
                safe_chains.append(old_to_new_chains[chain])
                migrated = True
            else:
                safe_chains.append(chain)
        data["safe_chains"] = safe_chains

        if isinstance(data["ledger_type"], int):
            old_to_new_ledgers = [ledger_type.value for ledger_type in LedgerType]
            data["ledger_type"] = old_to_new_ledgers[data["ledger_type"]]
            migrated = True

        safes = {}
        for chain, address in data["safes"].items():
            if str(chain).isnumeric():
                safes[old_to_new_chains[int(chain)]] = address
                migrated = True
            else:
                safes[chain] = address
        data["safes"] = safes

        if "optimistic" in data.get("safes", {}):
            data["safes"]["optimism"] = data["safes"].pop("optimistic")
            migrated = True

        if "optimistic" in data.get("safe_chains"):
            data["safe_chains"] = [
                "optimism" if chain == "optimistic" else chain
                for chain in data["safe_chains"]
            ]
            migrated = True

        if "canonical_backup_owner" not in data:
            try:
                data["canonical_backup_owner"] = cls._infer_canonical_backup_owner(
                    data=data
                )
            except Exception:  # pylint: disable=broad-except
                data["canonical_backup_owner"] = None
            migrated = True

        with open(wallet_path, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)

        return migrated


LEDGER_TYPE_TO_WALLET_CLASS = {
    LedgerType.ETHEREUM: EthereumMasterWallet,
}


class MasterWalletManager:
    """Master wallet manager."""

    def __init__(
        self,
        path: Path,
        password: t.Optional[str] = None,
    ) -> None:
        """Initialize master wallet manager."""
        self.path = path
        self._password = password

    @property
    def json(self) -> t.List[t.Dict]:
        """List of wallets"""
        return [wallet.json for wallet in self]

    @property
    def password(self) -> t.Optional[str]:
        """Password string."""
        if self._password is None:
            raise ValueError("Password not set.")
        return self._password

    @password.setter
    def password(self, value: t.Optional[str]) -> None:
        """Set password value."""
        self._password = value

    def setup(self) -> "MasterWalletManager":
        """Setup wallet manager."""
        self.path.mkdir(exist_ok=True)
        return self

    def create(self, ledger_type: LedgerType) -> t.Tuple[MasterWallet, t.List[str]]:
        """
        Create a master wallet

        :param ledger_type: Ledger type for the wallet.
        :return: Tuple of master wallet and mnemonic
        """
        if ledger_type == LedgerType.ETHEREUM:
            return EthereumMasterWallet.new(password=self.password, path=self.path)
        raise ValueError(f"{ledger_type} is not supported.")

    def import_from_mnemonic(
        self, ledger_type: LedgerType, mnemonic: str
    ) -> t.Tuple[MasterWallet, t.List[str]]:
        """
        Import a wallet from a BIP-39 mnemonic.

        Derives the Ethereum address from *mnemonic* and writes the encrypted
        keystores into this manager's ``path``.  The password currently set on
        this manager is used to encrypt the key material.

        :param ledger_type: Ledger type (only ``LedgerType.ETHEREUM`` supported).
        :param mnemonic: BIP-39 seed phrase (12, 15, 18, 21, or 24 words).
        :return: Tuple of (wallet, mnemonic word list).
        :raises ValueError: If ledger type is not supported.
        """
        if ledger_type == LedgerType.ETHEREUM:
            return EthereumMasterWallet.import_from_mnemonic(
                mnemonic=mnemonic,
                password=self.password,
                path=self.path,
            )
        raise ValueError(f"{ledger_type} is not supported.")

    def exists(self, ledger_type: LedgerType) -> bool:
        """
        Check if a wallet exists or not

        :param ledger_type: Ledger type for the wallet.
        :return: True if wallet exists, False otherwise.
        """
        return (self.path / ledger_type.config_file).exists() and (
            self.path / ledger_type.key_file
        ).exists()

    def load(self, ledger_type: LedgerType) -> MasterWallet:
        """
        Load master wallet

        :param ledger_type: Ledger type for the wallet.
        :return: Master wallet object
        """
        if ledger_type == LedgerType.ETHEREUM:
            wallet = EthereumMasterWallet.load(path=self.path)
        else:
            raise ValueError(f"{ledger_type} is not supported.")
        wallet.password = self.password
        return wallet

    def is_password_valid(self, password: str) -> bool:
        """Verifies if the provided password is valid."""
        for wallet in self:
            if not wallet.is_password_valid(password):
                return False

        return True

    def upgrade_mnemonic_encryption(self, password: str) -> None:
        """Re-encrypt every wallet's mnemonic file at the current hasher's cost; a wallet that fails is logged and skipped."""
        for ledger_type in LedgerType:
            if not self.exists(ledger_type=ledger_type):
                continue
            try:
                self.load(ledger_type=ledger_type).upgrade_mnemonic_encryption(password)
            except Exception:  # pylint: disable=broad-except
                logger.error(
                    "Could not re-encrypt the %s wallet's mnemonic in %s.",
                    ledger_type.name,
                    self.path,
                    exc_info=True,
                )

    def update_password(self, new_password: str) -> None:
        """Updates password of manager and wallets."""
        for wallet in self:
            wallet.password = self.password
            wallet.update_password(new_password)

        self.password = new_password

    @staticmethod
    def is_valid_bip39_mnemonic(mnemonic: str) -> bool:
        """Check that *mnemonic* is a syntactically valid BIP-39 phrase.

        This validates only word count and derivability — it does NOT cross-check
        against an existing stored key.  Use this for the fund-recovery flow where
        no Pearl account may exist on the current device.
        """
        try:
            w3 = Web3()
            w3.eth.account.enable_unaudited_hdwallet_features()
            w3.eth.account.from_mnemonic(mnemonic)
            return True
        except Exception:  # pylint: disable=broad-except
            return False

    def is_mnemonic_valid(self, mnemonic: str) -> bool:
        """Verifies if the provided BIP-39 mnemonic is valid."""
        for wallet in self:
            if not wallet.is_mnemonic_valid(mnemonic):
                return False
        return True

    def update_password_with_mnemonic(self, mnemonic: str, new_password: str) -> None:
        """Updates password using the mnemonic."""
        for wallet in self:
            wallet.update_password_with_mnemonic(mnemonic, new_password)

        self.password = new_password

    def __iter__(self) -> t.Iterator[MasterWallet]:
        """Iterate over master wallets."""
        for ledger_type in LedgerType:
            if not self.exists(ledger_type=ledger_type):
                continue
            yield LEDGER_TYPE_TO_WALLET_CLASS[ledger_type].load(path=self.path)
