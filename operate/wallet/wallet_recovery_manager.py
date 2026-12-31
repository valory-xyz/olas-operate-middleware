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

"""Wallet recovery manager"""

import enum
import shutil
import typing as t
import uuid
from dataclasses import dataclass, field
from logging import Logger
from pathlib import Path

from operate.account.user import UserAccount
from operate.constants import (
    KEYS_DIR,
    MSG_INVALID_PASSWORD,
    USER_JSON,
    WALLETS_DIR,
    ZERO_ADDRESS,
)
from operate.keys import KeysManager
from operate.ledger import get_default_ledger_api
from operate.ledger.profiles import DEFAULT_RECOVERY_TOPUPS
from operate.operate_types import ChainAmounts
from operate.resource import LocalResource
from operate.serialization import BigInt
from operate.services.manage import ServiceManager
from operate.utils.gnosis import (
    get_asset_balance,
    get_owners,
    log_unexpected_owners,
)
from operate.wallet.master import MasterWalletManager

RECOVERY_BUNDLE_PREFIX = "eb-"
RECOVERY_NEW_OBJECTS_DIR = "new"
RECOVERY_OLD_OBJECTS_DIR = "old"


class WalletRecoveryStatus(str, enum.Enum):
    """ProviderRequestStatus"""

    NOT_PREPARED = "NOT_PREPARED"
    PREPARED = "PREPARED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"

    def __str__(self) -> str:
        """__str__"""
        return self.value


class WalletRecoveryError(Exception):
    """WalletRecoveryError"""


@dataclass
class WalletRecoveryManagerData(LocalResource):
    """BridgeManagerData"""

    path: Path
    version: int = 1
    last_prepared_bundle_id: t.Optional[str] = None
    new_agent_keys: t.Dict[str, t.Dict[str, str]] = field(default_factory=dict)

    _file = "wallet_recovery.json"


class WalletRecoveryManager:
    """WalletRecoveryManager"""

    def __init__(
        self,
        path: Path,
        logger: Logger,
        wallet_manager: MasterWalletManager,
        service_manager: ServiceManager,
    ) -> None:
        """Initialize wallet recovery manager."""
        self.path = path
        self.logger = logger
        self.wallet_manager = wallet_manager
        self.service_manager = service_manager

        path.mkdir(parents=True, exist_ok=True)
        file = path / WalletRecoveryManagerData._file
        if not file.exists():
            WalletRecoveryManagerData(path=path).store()

        self.data: WalletRecoveryManagerData = t.cast(
            WalletRecoveryManagerData, WalletRecoveryManagerData.load(path)
        )

    def prepare_recovery(  # pylint: disable=too-many-locals
        self, new_password: str
    ) -> t.Dict:
        """Prepare recovery"""
        self.logger.info("[WALLET RECOVERY MANAGER] Prepare recovery started.")

        try:
            _ = self.wallet_manager.password
        except ValueError:
            pass
        else:
            raise WalletRecoveryError(
                "Wallet recovery cannot be executed while logged in."
            )

        if not new_password:
            raise ValueError("'new_password' must be a non-empty string.")

        for wallet in self.wallet_manager:
            for chain, safe in wallet.safes.items():
                ledger_api = get_default_ledger_api(chain)
                owners = get_owners(ledger_api=ledger_api, safe=safe)
                log_unexpected_owners(
                    chain, safe, owners, [wallet.address], wallet.canonical_backup_owner
                )

                if wallet.address not in owners:
                    self.logger.warning(
                        f"Wallet {wallet.address} is not an owner of Safe {safe} on {chain.value}. (Interrupted swapping of Safe owners?)"
                    )

                backup_owners = set(owners) - {wallet.address}
                if len(backup_owners) < 1:
                    raise WalletRecoveryError(
                        f"Safe {safe} on {chain.value} has less than 1 backup owner."
                    )

        last_prepared_bundle_id = self.data.last_prepared_bundle_id
        if (
            last_prepared_bundle_id is not None
            and self.status()["num_safes_with_new_wallet"] > 0
        ):
            self.logger.info(
                f"[WALLET RECOVERY MANAGER] Uncompleted bundle {last_prepared_bundle_id} has Safes with new wallet."
            )
            return self._load_bundle(
                bundle_id=last_prepared_bundle_id, new_password=new_password
            )

        # Create new recovery bundle
        bundle_id = f"{RECOVERY_BUNDLE_PREFIX}{str(uuid.uuid4())}"
        new_root = self.path / bundle_id / RECOVERY_NEW_OBJECTS_DIR
        new_root.mkdir(parents=True, exist_ok=False)
        UserAccount.new(new_password, new_root / USER_JSON)

        new_wallets_path = new_root / WALLETS_DIR
        new_wallet_manager = MasterWalletManager(
            path=new_wallets_path, password=new_password
        )
        new_wallet_manager.setup()

        for wallet in self.wallet_manager:
            ledger_type = wallet.ledger_type
            new_wallet, _ = new_wallet_manager.create(ledger_type=ledger_type)
            self.logger.info(
                f"[WALLET RECOVERY MANAGER] Created new wallet {ledger_type=} {new_wallet.address=}"
            )

        new_keys_manager = KeysManager(
            path=new_root / KEYS_DIR, password=new_password, logger=self.logger
        )

        new_agent_keys = self.data.new_agent_keys
        for service in self.service_manager.get_all_services()[0]:
            service_config_id = service.service_config_id
            new_agent_keys.setdefault(service_config_id, {})
            for agent_address in service.agent_addresses:
                new_agent_address = new_keys_manager.create()
                new_agent_keys[service_config_id][agent_address] = new_agent_address

        self.data.last_prepared_bundle_id = bundle_id
        self.data.store()
        self.logger.info(
            "[WALLET RECOVERY MANAGER] Prepare recovery finished with new bundle."
        )
        return self._load_bundle(bundle_id=bundle_id, new_password=new_password)

    def _load_bundle(  # pylint: disable=too-many-locals
        self, bundle_id: str, new_password: t.Optional[str] = None
    ) -> t.Dict:
        new_root = self.path / bundle_id / RECOVERY_NEW_OBJECTS_DIR

        new_user_account = UserAccount.load(new_root / USER_JSON)
        if new_password is not None and not new_user_account.is_valid(
            password=new_password
        ):
            raise ValueError(MSG_INVALID_PASSWORD)

        new_wallets_path = new_root / WALLETS_DIR
        new_wallet_manager = MasterWalletManager(
            path=new_wallets_path, password=new_password
        )

        num_safes = 0
        num_safes_with_new_wallet = 0
        num_safes_with_old_wallet = 0
        num_safes_with_both_wallets = 0
        backup_owner_sets = set()

        wallets = []
        for wallet in self.wallet_manager:
            new_wallet = next(
                (w for w in new_wallet_manager if w.ledger_type == wallet.ledger_type)
            )
            new_mnemonic = None
            if new_password:
                new_mnemonic = new_wallet.decrypt_mnemonic(password=new_password)

            wallet_json = wallet.json

            for chain, safe in wallet.safes.items():
                chain_str = chain.value
                ledger_api = get_default_ledger_api(chain)
                owners = get_owners(ledger_api=ledger_api, safe=safe)
                log_unexpected_owners(
                    chain,
                    safe,
                    owners,
                    [wallet.address, new_wallet.address],
                    wallet.canonical_backup_owner,
                )
                backup_owners = list(set(owners) - {wallet.address, new_wallet.address})
                backup_owner_sets.add(frozenset(backup_owners))

                num_safes += 1
                if new_wallet.address in owners and wallet.address in owners:
                    num_safes_with_both_wallets += 1
                if new_wallet.address in owners:
                    num_safes_with_new_wallet += 1
                if wallet.address in owners:
                    num_safes_with_old_wallet += 1

                wallet_json["safes"][chain_str] = {
                    safe: {
                        "owners": owners,
                        "backup_owners": backup_owners,
                        "owner_to_remove": (
                            wallet.address if wallet.address in owners else None
                        ),
                        "owner_to_add": (
                            new_wallet.address
                            if new_wallet.address not in owners
                            else None
                        ),
                    }
                }

            wallets.append(
                {
                    "current_wallet": wallet_json,
                    "new_wallet": new_wallet.json,
                    "new_mnemonic": new_mnemonic,
                }
            )

        if num_safes_with_new_wallet == 0:
            status = WalletRecoveryStatus.PREPARED
        elif num_safes_with_new_wallet < num_safes:
            status = WalletRecoveryStatus.IN_PROGRESS
        else:
            status = WalletRecoveryStatus.COMPLETED

        return {
            "id": bundle_id,
            "wallets": wallets,
            "status": status,
            "all_safes_have_backup_owner": all(
                len(owners) >= 1 for owners in backup_owner_sets
            ),
            "consistent_backup_owner": len(backup_owner_sets) == 1,
            "consistent_backup_owner_count": all(
                len(owners) == 1 for owners in backup_owner_sets
            ),
            "prepared": bundle_id is not None,
            "has_swaps": num_safes_with_new_wallet > 0,
            "has_pending_swaps": num_safes_with_new_wallet < num_safes,
            "num_safes": num_safes,
            "num_safes_with_new_wallet": num_safes_with_new_wallet,
            "num_safes_with_old_wallet": num_safes_with_old_wallet,
            "num_safes_with_both_wallets": num_safes_with_both_wallets,
        }

    def recovery_requirements(  # pylint: disable=too-many-locals
        self,
    ) -> t.Dict[str, t.Any]:
        """Get recovery funding requirements for backup owners."""

        bundle_id = self.data.last_prepared_bundle_id
        if not bundle_id:
            return {}

        balances = ChainAmounts()
        requirements = ChainAmounts()
        pending_backup_owner_swaps: t.Dict = {}

        new_root = self.path / bundle_id / RECOVERY_NEW_OBJECTS_DIR
        new_wallets_path = new_root / WALLETS_DIR
        new_wallet_manager = MasterWalletManager(path=new_wallets_path, password=None)

        for wallet in self.wallet_manager:
            new_wallet = next(
                (w for w in new_wallet_manager if w.ledger_type == wallet.ledger_type)
            )
            for chain, safe in wallet.safes.items():
                chain_str = chain.value
                balances.setdefault(chain_str, {})
                requirements.setdefault(chain_str, {})

                ledger_api = get_default_ledger_api(chain)
                owners = get_owners(ledger_api=ledger_api, safe=safe)
                log_unexpected_owners(
                    chain,
                    safe,
                    owners,
                    [wallet.address, new_wallet.address],
                    wallet.canonical_backup_owner,
                )
                backup_owners = set(owners) - {wallet.address} - {new_wallet.address}

                if len(backup_owners) != 1:
                    self.logger.warning(
                        f"[WALLET RECOVERY MANAGER] Safe {safe} on {chain.value} has unexpected number of backup owners: {len(backup_owners)}."
                    )

                for backup_owner in backup_owners:
                    balances[chain_str].setdefault(backup_owner, {})
                    balances[chain_str][backup_owner][ZERO_ADDRESS] = get_asset_balance(
                        ledger_api=ledger_api,
                        asset_address=ZERO_ADDRESS,
                        address=backup_owner,
                        raise_on_invalid_address=False,
                    )
                    requirements[chain_str].setdefault(backup_owner, {}).setdefault(
                        ZERO_ADDRESS, BigInt(0)
                    )
                    if new_wallet.address not in owners:
                        requirements[chain_str][backup_owner][
                            ZERO_ADDRESS
                        ] += DEFAULT_RECOVERY_TOPUPS[chain][ZERO_ADDRESS]
                        pending_backup_owner_swaps.setdefault(chain_str, [])
                        if safe not in pending_backup_owner_swaps[chain_str]:
                            pending_backup_owner_swaps[chain_str].append(safe)

        refill_requirements = ChainAmounts.shortfalls(
            requirements=requirements, balances=balances
        )
        is_refill_required = any(
            amount > 0
            for address in refill_requirements.values()
            for assets in address.values()
            for amount in assets.values()
        )

        return {
            "balances": balances.json,
            "total_requirements": requirements.json,
            "refill_requirements": refill_requirements.json,
            "is_refill_required": is_refill_required,
            "pending_backup_owner_swaps": pending_backup_owner_swaps,
        }

    def status(self) -> t.Dict[str, t.Any]:
        """Get recovery status."""
        bundle_id = self.data.last_prepared_bundle_id
        if bundle_id is None:
            backup_owner_sets = set()
            for wallet in self.wallet_manager:
                for chain, safe in wallet.safes.items():
                    ledger_api = get_default_ledger_api(chain)
                    owners = get_owners(ledger_api=ledger_api, safe=safe)
                    log_unexpected_owners(
                        chain,
                        safe,
                        owners,
                        [wallet.address],
                        wallet.canonical_backup_owner,
                    )
                    backup_owners = list(set(owners) - {wallet.address})
                    backup_owner_sets.add(frozenset(backup_owners))

            return {
                "id": None,
                "wallets": [],
                "status": WalletRecoveryStatus.NOT_PREPARED,
                "all_safes_have_backup_owner": all(
                    len(owners) >= 1 for owners in backup_owner_sets
                ),
                "consistent_backup_owner": len(backup_owner_sets) == 1,
                "consistent_backup_owner_count": all(
                    len(owners) == 1 for owners in backup_owner_sets
                ),
                "prepared": False,
                "bundle_id": bundle_id,
                "has_swaps": False,
                "has_pending_swaps": False,
                "num_safes": 0,
                "num_safes_with_new_wallet": 0,
                "num_safes_with_old_wallet": 0,
                "num_safes_with_both_wallets": 0,
            }

        return self._load_bundle(bundle_id=bundle_id)

    def complete_recovery(  # pylint: disable=too-many-locals,too-many-statements
        self, raise_if_inconsistent_owners: bool = True
    ) -> None:
        """Complete recovery"""
        self.logger.info("[WALLET RECOVERY MANAGER] Complete recovery started.")

        def _report_issue(msg: str) -> None:
            self.logger.warning(f"[WALLET RECOVERY MANAGER] {msg}")
            if raise_if_inconsistent_owners:
                raise WalletRecoveryError(f"{msg}")

        try:
            _ = self.wallet_manager.password
        except ValueError:
            pass
        else:
            raise WalletRecoveryError(
                "Wallet recovery cannot be executed while logged in."
            )

        bundle_id = self.data.last_prepared_bundle_id

        if not bundle_id:
            raise WalletRecoveryError("No prepared bundle found.")

        root = self.path.parent  # .operate root
        wallets_path = root / WALLETS_DIR
        new_root = self.path / bundle_id / RECOVERY_NEW_OBJECTS_DIR
        new_wallets_path = new_root / WALLETS_DIR
        new_keys_path = new_root / KEYS_DIR
        old_root = self.path / bundle_id / RECOVERY_OLD_OBJECTS_DIR

        if not new_root.exists() or not new_root.is_dir():
            raise RuntimeError(f"Recovery bundle {bundle_id} does not exist.")

        if old_root.exists() and old_root.is_dir():
            raise RuntimeError(
                f"Recovery bundle {bundle_id} has been executed already."
            )

        new_wallet_manager = MasterWalletManager(path=new_wallets_path, password=None)

        ledger_types = {item.ledger_type for item in self.wallet_manager}
        new_ledger_types = {item.ledger_type for item in new_wallet_manager}

        if ledger_types != new_ledger_types:
            raise WalletRecoveryError(
                f"Ledger type mismatch: {ledger_types=}, {new_ledger_types=}."
            )

        for wallet in self.wallet_manager:
            new_wallet = next(
                (w for w in new_wallet_manager if w.ledger_type == wallet.ledger_type)
            )

            all_backup_owners = set()
            for chain, safe in wallet.safes.items():
                ledger_api = get_default_ledger_api(chain)
                owners = get_owners(ledger_api=ledger_api, safe=safe)
                log_unexpected_owners(
                    chain,
                    safe,
                    owners,
                    [wallet.address, new_wallet.address],
                    wallet.canonical_backup_owner,
                )
                if new_wallet.address not in owners:
                    raise WalletRecoveryError(
                        f"Incorrect owners. Wallet {new_wallet.address} is not an owner of Safe {safe} on {chain}."
                    )
                if wallet.address in owners:
                    _report_issue(
                        f"Inconsistent owners. Current wallet {wallet.address} is still an owner of Safe {safe} on {chain}."
                    )
                if len(owners) != 2:
                    _report_issue(
                        f"Inconsistent owners. Safe {safe} on {chain} has {len(owners)} != 2 owners."
                    )
                all_backup_owners.update(set(owners) - {new_wallet.address})

            if len(all_backup_owners) != 1:
                _report_issue(
                    f"Inconsistent owners. Backup owners differ across Safes on chains {', '.join(chain.value for chain in wallet.safes.keys())}. "
                    f"Found backup owners: {', '.join(map(str, all_backup_owners))}."
                )

            new_wallet.safes = wallet.safes.copy()
            new_wallet.safe_chains = wallet.safe_chains.copy()
            new_wallet.safe_nonce = wallet.safe_nonce
            new_wallet.store()

        # Update configuration recovery
        try:
            old_root.mkdir(parents=True, exist_ok=False)
            shutil.move(wallets_path, old_root)
            for file in root.glob(f"{USER_JSON}*"):
                shutil.move(file, old_root / file.name)

            shutil.copytree(
                new_wallets_path, root / new_wallets_path.name, dirs_exist_ok=True
            )
            for file in new_root.glob(f"{USER_JSON}*"):
                shutil.copy2(file, root / file.name)
            for file in new_keys_path.iterdir():
                shutil.copy2(file, root / KEYS_DIR / file.name)

            new_agent_keys = self.data.new_agent_keys
            for service in self.service_manager.get_all_services()[0]:
                service_config_id = service.service_config_id
                service.agent_addresses = [
                    new_agent_keys[service_config_id][addr]
                    for addr in service.agent_addresses
                ]
                service.store()

            self.data.last_prepared_bundle_id = None
            self.data.store()
        except Exception as e:
            raise RuntimeError from e

        self.logger.info("[WALLET RECOVERY MANAGER] Complete recovery finished.")
