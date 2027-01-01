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
"""Tests of the checks on a new Pearl Wallet, and on the owners of existing ones."""

import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from web3 import Web3

from operate.constants import ZERO_ADDRESS
from operate.exceptions import BackupOwnerCheckFailedError, BackupOwnerNotLinkedError
from operate.operate_types import Chain
from operate.utils.gnosis import log_unexpected_owners
from operate.utils.safe_address import expected_pearl_wallet, pearl_wallet_salt
from operate.wallet.master import CreateSafeStatus, EthereumMasterWallet

MODULE = "operate.wallet.master"
OWNER = "0x587b16aC5f8FCC0B180826b0BA6fCb55a1AbC615"
BACKUP = "0x" + "c" * 40
OTHER = "0x" + "9" * 40
# What the Safe factory answered for OWNER with `pearl_wallet_salt(OWNER)`.
EXPECTED = "0xDC984EE3C736B2032e3f419626fcF92Ac1C3a719"
CREATE_TX = "0x" + "1" * 64


class FakeChain:
    """The Safes on a chain, as the wallet's RPC reports them."""

    def __init__(self) -> None:
        """Start with no Safe."""
        self.owners: t.Dict[str, t.List[str]] = {}
        self.created: t.List[int] = []
        self.reported: t.Optional[str] = None
        self.read_error: t.Optional[Exception] = None
        self.ledger_api = MagicMock()
        self.ledger_api.api.eth.get_code.side_effect = lambda address: (
            b"\x01" if address in self.owners else b""
        )

    def create_safe(
        self, ledger_api: t.Any, crypto: t.Any, salt_nonce: int
    ) -> t.Tuple[str, str]:
        """Create a Safe owned by the Master EOA."""
        self.created.append(salt_nonce)
        safe = expected_pearl_wallet(Chain.GNOSIS, OWNER, salt_nonce)
        self.owners.setdefault(safe, [OWNER])
        return self.reported or safe.lower(), CREATE_TX

    def get_owners(self, ledger_api: t.Any, safe: str) -> t.List[str]:
        """Owners of a Safe."""
        if self.read_error is not None:
            raise self.read_error
        return list(self.owners.get(safe, []))

    def add_owner(
        self, ledger_api: t.Any, crypto: t.Any, safe: str, owner: str
    ) -> None:
        """Add the backup owner."""
        self.owners[safe].append(owner)


@pytest.fixture(name="chain")
def chain_() -> t.Iterator[FakeChain]:
    """Every chain is the same fake one."""
    chain = FakeChain()
    with (
        patch(f"{MODULE}.get_default_ledger_api", return_value=chain.ledger_api),
        patch(f"{MODULE}.create_gnosis_safe", side_effect=chain.create_safe),
        patch(f"{MODULE}.get_owners", side_effect=chain.get_owners),
        patch("operate.utils.gnosis.get_owners", side_effect=chain.get_owners),
        patch(f"{MODULE}.add_owner", side_effect=chain.add_owner),
        patch(f"{MODULE}.get_assets_balances", return_value={OWNER: {}}),
    ):
        yield chain


@pytest.fixture(name="wallet")
def wallet_(tmp_path: Path) -> EthereumMasterWallet:
    """A wallet without Safes."""
    wallet = EthereumMasterWallet(path=tmp_path, address=OWNER, safe_chains=[])
    wallet._crypto = MagicMock()  # pylint: disable=protected-access
    wallet.canonical_backup_owner = BACKUP
    wallet.store()
    return wallet


def _saved(wallet: EthereumMasterWallet) -> EthereumMasterWallet:
    return EthereumMasterWallet.load(wallet.path)


def _assert_nothing_saved(wallet: EthereumMasterWallet) -> None:
    for state in (wallet, _saved(wallet)):
        assert state.safes == {}
        assert state.safe_chains == []
        assert state.safe_nonce is None


def test_number_and_address_do_not_change() -> None:
    """A Retry after an update works out the same address."""
    salt = pearl_wallet_salt(OWNER)

    assert pearl_wallet_salt(OWNER.lower()) == salt
    assert {expected_pearl_wallet(chain, OWNER, salt) for chain in Chain} == {EXPECTED}


def test_new_wallet_is_verified_then_saved(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """The address is saved after its owners were read; the backup owner follows."""
    saved_when_read = []

    def _get_owners(ledger_api: t.Any, safe: str) -> t.List[str]:
        saved_when_read.append(dict(_saved(wallet).safes))
        return chain.get_owners(ledger_api, safe)

    with patch(f"{MODULE}.get_owners", side_effect=_get_owners):
        assert wallet.create_safe(Chain.GNOSIS) == CREATE_TX

    assert saved_when_read == [{}]
    assert _saved(wallet).safes == {Chain.GNOSIS: EXPECTED}
    assert _saved(wallet).safe_chains == [Chain.GNOSIS]
    assert _saved(wallet).safe_nonce == pearl_wallet_salt(OWNER)
    assert chain.owners[EXPECTED] == [OWNER, BACKUP]


def test_new_wallet_refuses_other_address(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """A wallet reported elsewhere is neither saved nor funded."""
    chain.reported = OTHER

    with patch.object(wallet, "transfer") as transfer:
        result = wallet.create_safe_and_transfer_excess(Chain.GNOSIS)

    assert result["status"] == CreateSafeStatus.SAFE_CREATION_FAILED
    transfer.assert_not_called()
    _assert_nothing_saved(wallet)


@pytest.mark.parametrize("exists", [False, True], ids=["created", "already-there"])
@pytest.mark.parametrize(
    ("owners", "error"),
    [
        ([OTHER], None),
        ([OWNER, OTHER], None),
        ([BACKUP], None),
        ([OWNER, BACKUP, OTHER], None),
        ([], None),
        ([OWNER], ConnectionError("rpc down")),
    ],
)
def test_new_wallet_refuses_owners(
    chain: FakeChain,
    wallet: EthereumMasterWallet,
    exists: bool,
    owners: t.List[str],
    error: t.Optional[Exception],
) -> None:
    """A wallet with other owners, or unreadable ones, is neither saved nor funded."""
    chain.owners[EXPECTED] = owners
    chain.read_error = error
    if not exists:
        chain.ledger_api.api.eth.get_code.side_effect = lambda _: b""

    with patch.object(wallet, "transfer") as transfer:
        result = wallet.create_safe_and_transfer_excess(Chain.GNOSIS)

    assert result["status"] == CreateSafeStatus.SAFE_CREATION_FAILED
    assert bool(chain.created) is not exists
    transfer.assert_not_called()
    _assert_nothing_saved(wallet)


def test_new_wallet_has_no_backup_owner_yet(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """A wallet that was just created is owned by the main key alone."""
    chain.owners[EXPECTED] = [OWNER, BACKUP]
    chain.ledger_api.api.eth.get_code.side_effect = lambda _: b""

    with pytest.raises(RuntimeError, match="unexpected owners"):
        wallet.create_safe(Chain.GNOSIS)

    _assert_nothing_saved(wallet)


@pytest.mark.parametrize("owners", [[OWNER], [OWNER.lower(), BACKUP]])
def test_retry_uses_existing_wallet(
    chain: FakeChain, wallet: EthereumMasterWallet, owners: t.List[str]
) -> None:
    """Pearl stopped before saving: Retry finds the wallet and creates no second one."""
    with patch.object(wallet, "store", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            wallet.create_safe(Chain.GNOSIS)
    chain.owners[EXPECTED] = list(owners)

    restarted = _saved(wallet)
    restarted._crypto = MagicMock()  # pylint: disable=protected-access
    assert restarted.create_safe(Chain.GNOSIS) is None

    assert len(chain.created) == 1
    assert restarted.safes == {Chain.GNOSIS: EXPECTED}
    assert len(chain.owners[EXPECTED]) == 2
    assert chain.owners[EXPECTED][1] == BACKUP


@pytest.mark.parametrize(
    ("linked", "given"),
    [(BACKUP, None), (BACKUP, BACKUP), (None, BACKUP), (None, None)],
)
def test_retry_adds_a_missing_backup_owner(
    chain: FakeChain,
    wallet: EthereumMasterWallet,
    linked: t.Optional[str],
    given: t.Optional[str],
) -> None:
    """A saved wallet without its backup owner gets it before any funds, on every Retry."""
    failed = RuntimeError("rpc down")
    wallet.canonical_backup_owner = linked
    other_safe = "0x" + "5" * 40
    wallet.safes = {Chain.BASE: other_safe}  # shares it, or shows a given one
    chain.owners[other_safe] = [OWNER, BACKUP]
    with (
        patch.object(wallet, "transfer") as transfer,
        patch(f"{MODULE}.get_assets_balances", return_value={EXPECTED: {}}),
    ):
        with patch(f"{MODULE}.add_owner", side_effect=failed):
            for _ in range(2):
                result = wallet.create_safe_and_transfer_excess(
                    Chain.GNOSIS, given, {ZERO_ADDRESS: 1}
                )
                assert result["status"] == CreateSafeStatus.SAFE_CREATION_FAILED
        assert wallet.safes[Chain.GNOSIS] == EXPECTED
        transfer.assert_not_called()

        result = wallet.create_safe_and_transfer_excess(
            Chain.GNOSIS, given, {ZERO_ADDRESS: 1}
        )

    assert result["status"] == CreateSafeStatus.SAFE_EXISTS_TRANSFER_COMPLETED
    assert [owner.lower() for owner in chain.owners[EXPECTED]] == [
        OWNER.lower(),
        BACKUP,
    ]
    assert len(chain.created) == 1
    transfer.assert_called_once()


def test_given_backup_owner_is_added_though_the_other_wallets_share_none(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """Which of several backup owners is meant follows from the given one."""
    wallet.create_safe(Chain.GNOSIS)
    wallet.canonical_backup_owner = None
    wallet.safes[Chain.BASE] = "0x" + "5" * 40
    wallet.safes[Chain.POLYGON] = "0x" + "6" * 40
    chain.owners = {
        EXPECTED: [OWNER],
        wallet.safes[Chain.BASE]: [OWNER, BACKUP],
        wallet.safes[Chain.POLYGON]: [OWNER, OTHER],
    }

    wallet.create_safe_and_transfer_excess(Chain.GNOSIS, BACKUP)

    assert [owner.lower() for owner in chain.owners[EXPECTED]] == [
        OWNER.lower(),
        BACKUP,
    ]


def test_existing_wallet_without_a_known_backup_owner_is_accepted(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """The main key alone is fine if no backup owner is linked or given."""
    wallet.canonical_backup_owner = None
    chain.owners[EXPECTED] = [OWNER]

    assert wallet.create_safe(Chain.GNOSIS) is None

    assert _saved(wallet).safes == {Chain.GNOSIS: EXPECTED}
    assert chain.owners[EXPECTED] == [OWNER]


def test_existing_wallet_with_an_unknown_second_owner_is_refused(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """Without a linked or given backup owner, any second owner is unexpected."""
    wallet.canonical_backup_owner = None
    chain.owners[EXPECTED] = [OWNER, OTHER]

    with pytest.raises(RuntimeError, match="unexpected owners"):
        wallet.create_safe(Chain.GNOSIS)

    _assert_nothing_saved(wallet)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ConnectionError("rpc down"), "rpc down"),
        (None, f"Read no owners for Safe {EXPECTED}"),
    ],
)
def test_saved_wallet_with_unreadable_owners_is_not_funded(
    chain: FakeChain,
    wallet: EthereumMasterWallet,
    error: t.Optional[Exception],
    reason: str,
) -> None:
    """Without its owners, Pearl can't tell whether the backup owner is there."""
    wallet.create_safe(Chain.GNOSIS)
    chain.read_error = error
    chain.owners[EXPECTED] = []

    with (
        patch.object(wallet, "transfer") as transfer,
        patch(f"{MODULE}.logger") as logger,
    ):
        result = wallet.create_safe_and_transfer_excess(Chain.GNOSIS)

    assert result["status"] == CreateSafeStatus.SAFE_CREATION_FAILED
    transfer.assert_not_called()
    assert "Safe on gnosis" in logger.error.call_args.args[0]
    assert reason in logger.error.call_args.args[0]


def test_saved_wallet_refuses_a_backup_owner_that_is_not_linked(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """A saved wallet that lacks its backup owner gets only the linked one."""
    with patch(f"{MODULE}.add_owner", side_effect=RuntimeError("rpc down")):
        wallet.create_safe_and_transfer_excess(Chain.GNOSIS)
    assert chain.owners[EXPECTED] == [OWNER]

    with pytest.raises(BackupOwnerNotLinkedError):
        wallet.create_safe_and_transfer_excess(Chain.GNOSIS, OTHER)

    assert chain.owners[EXPECTED] == [OWNER]


def test_saved_wallet_without_a_shared_backup_owner_is_left_as_it_is(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """If no other wallet has a backup owner either, there is none to add."""
    wallet.create_safe(Chain.GNOSIS)
    other_safe = "0x" + "5" * 40
    chain.owners = {EXPECTED: [OWNER], other_safe: [OWNER]}
    wallet.safes[Chain.BASE] = other_safe
    wallet.canonical_backup_owner = None

    with patch(f"{MODULE}.logger") as logger:
        result = wallet.create_safe_and_transfer_excess(Chain.GNOSIS)

    assert result["status"] != CreateSafeStatus.SAFE_CREATION_FAILED
    assert chain.owners[EXPECTED] == [OWNER]
    message = logger.warning.call_args.args[0]
    assert f"{EXPECTED} on gnosis stays without a backup owner" in message


def test_unreadable_other_wallet_is_not_a_failed_creation(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """Whether a backup owner is missing can't be told yet, and nothing is funded."""
    wallet.create_safe(Chain.GNOSIS)
    chain.owners[EXPECTED] = [OWNER]
    wallet.safes[Chain.BASE] = "0x" + "5" * 40  # its owners read as none
    wallet.canonical_backup_owner = None

    with (
        patch.object(wallet, "transfer") as transfer,
        pytest.raises(BackupOwnerCheckFailedError),
    ):
        wallet.create_safe_and_transfer_excess(Chain.GNOSIS)

    transfer.assert_not_called()


def test_missing_backup_owner_is_noticed_in_any_case(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """The main key is recognised however the RPC spells its address."""
    wallet.create_safe(Chain.GNOSIS)
    chain.owners[EXPECTED] = [OWNER.lower()]

    wallet.create_safe_and_transfer_excess(Chain.GNOSIS)

    assert len(chain.owners[EXPECTED]) == 2


def test_wallet_of_another_single_owner_gets_no_backup_owner(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """Only the main key can add an owner, so a wallet it doesn't own is left as it is."""
    wallet.create_safe(Chain.GNOSIS)
    chain.owners[EXPECTED] = [OTHER]

    result = wallet.create_safe_and_transfer_excess(Chain.GNOSIS)

    assert result["status"] != CreateSafeStatus.SAFE_CREATION_FAILED
    assert chain.owners[EXPECTED] == [OTHER]


def test_saved_wallet_without_a_linked_backup_owner_is_funded(
    chain: FakeChain, wallet: EthereumMasterWallet
) -> None:
    """With no backup wallet to add, the owners aren't needed."""
    wallet.create_safe(Chain.GNOSIS)
    wallet.canonical_backup_owner = None
    chain.read_error = ConnectionError("rpc down")

    result = wallet.create_safe_and_transfer_excess(Chain.GNOSIS)

    assert result["status"] != CreateSafeStatus.SAFE_CREATION_FAILED


@pytest.mark.parametrize("saved_number", [0, 12345])
def test_saved_number_is_kept(
    chain: FakeChain, wallet: EthereumMasterWallet, saved_number: int
) -> None:
    """A number saved before keeps the wallet at one address on every chain."""
    wallet.safe_nonce = saved_number

    wallet.create_safe(Chain.GNOSIS)

    assert chain.created == [saved_number]
    assert wallet.safes[Chain.GNOSIS] == expected_pearl_wallet(
        Chain.GNOSIS, OWNER, saved_number
    )
    assert _saved(wallet).safe_nonce == saved_number


@pytest.mark.parametrize(
    ("owners", "backup", "logged"),
    [
        ([OWNER, BACKUP], BACKUP, None),
        ([OWNER.lower(), BACKUP.upper().replace("X", "x")], BACKUP, None),
        ([OWNER], BACKUP, None),
        ([OWNER, OTHER], BACKUP, OTHER),
        ([OWNER, BACKUP, OTHER], BACKUP, OTHER),
        ([OWNER, OTHER], None, None),
        ([OWNER, BACKUP, OTHER], None, f"{BACKUP}, {OTHER}"),
    ],
)
def test_unexpected_owner_is_logged(
    owners: t.List[str], backup: t.Optional[str], logged: t.Optional[str]
) -> None:
    """An owner other than the main key and the backup wallet is logged."""
    with patch("operate.utils.gnosis.logger") as logger:
        log_unexpected_owners(Chain.GNOSIS, EXPECTED, owners, [OWNER], backup)

    if logged is None:
        logger.warning.assert_not_called()
    else:
        assert logger.warning.call_args.args[0].endswith(f"owners: {logged}.")


@pytest.mark.parametrize(
    "read",
    [
        lambda wallet: wallet.backup_owner_status(),
        lambda wallet: wallet.sync_backup_owner(),
        lambda wallet: wallet.update_backup_owner(Chain.GNOSIS, BACKUP),
        lambda wallet: wallet.extended_json,
        lambda wallet: wallet._safe_owners(),  # pylint: disable=protected-access
    ],
    ids=["status", "sync", "update", "extended-json", "safe-owners"],
)
@pytest.mark.parametrize("other", [OTHER, BACKUP])
def test_every_read_logs_unexpected_owners(
    chain: FakeChain,
    wallet: EthereumMasterWallet,
    read: t.Callable[[EthereumMasterWallet], t.Any],
    other: str,
) -> None:
    """Every read logs an owner that isn't the linked backup wallet, and none is blocked."""
    wallet.safes = {Chain.GNOSIS: EXPECTED}
    wallet.safe_chains = [Chain.GNOSIS]
    chain.owners[EXPECTED] = [OWNER, other]

    with (
        patch("operate.utils.gnosis.logger") as logger,
        patch(f"{MODULE}.swap_owner"),
        patch.object(wallet, "get_balance", return_value=0),
    ):
        read(wallet)

    if other == BACKUP:
        logger.warning.assert_not_called()
    else:
        message = logger.warning.call_args.args[0]
        assert OTHER in message
        assert "on gnosis" in message


def test_owners_are_read_on_the_chain_of_each_wallet(
    wallet: EthereumMasterWallet,
) -> None:
    """Each Safe is asked through the RPC of its own chain."""
    wallet.safes = {Chain.GNOSIS: EXPECTED, Chain.BASE: OTHER}
    owners = {(Chain.GNOSIS, EXPECTED): [OWNER], (Chain.BASE, OTHER): [OWNER, BACKUP]}

    with (
        patch(f"{MODULE}.get_default_ledger_api", side_effect=lambda chain: chain),
        patch(
            "operate.utils.gnosis.get_owners",
            side_effect=lambda ledger_api, safe: owners[ledger_api, safe],
        ),
    ):
        read = wallet._safe_owners()  # pylint: disable=protected-access

    assert read == [[OWNER], [OWNER, Web3.to_checksum_address(BACKUP)]]


@pytest.mark.parametrize("others", [[BACKUP], [BACKUP, OTHER]])
def test_inferring_the_backup_owner_logs_unexpected_owners(
    chain: FakeChain, others: t.List[str]
) -> None:
    """One other owner is the backup wallet; with two, none is inferred and that is logged."""
    chain.owners[EXPECTED] = [OWNER, *others]

    with (
        patch("operate.utils.gnosis.logger") as logger,
        patch(f"{MODULE}.get_default_ledger_api"),
    ):
        inferred = EthereumMasterWallet._infer_canonical_backup_owner(  # pylint: disable=protected-access
            {"address": OWNER, "safes": {"gnosis": EXPECTED}}
        )

    if others == [BACKUP]:
        assert inferred == BACKUP
        logger.warning.assert_not_called()
    else:
        assert inferred is None
        assert OTHER in logger.warning.call_args.args[0]
