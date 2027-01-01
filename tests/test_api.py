# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2024 Valory AG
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

"""Tests for APIs."""

import typing as t
from http import HTTPStatus
from pathlib import Path
from typing import List, Tuple
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from operate.cli import create_app
from operate.constants import (
    MIN_PASSWORD_LENGTH,
    MSG_SAFE_CREATED_TRANSFER_COMPLETED,
    MSG_SAFE_CREATED_TRANSFER_FAILED,
    MSG_SAFE_CREATION_FAILED,
    MSG_SAFE_EXISTS_AND_FUNDED,
    MSG_SAFE_EXISTS_TRANSFER_COMPLETED,
    MSG_SAFE_EXISTS_TRANSFER_FAILED,
    OPERATE,
    ZERO_ADDRESS,
)
from operate.exceptions import (
    BackupOwnerCheckFailedError,
    BackupOwnerError,
    BackupOwnerNotLinkedError,
)
from operate.ledger import get_default_ledger_api
from operate.ledger.profiles import (
    DEFAULT_EOA_TOPUPS,
    DEFAULT_NEW_SAFE_FUNDS,
    ERC20_TOKENS,
    OLAS,
    PUSD,
    USDC,
)
from operate.operate_types import Chain, LedgerType
from operate.utils import subtract_dicts
from operate.utils.gnosis import get_asset_balance, get_assets_balances
from operate.wallet.master import CreateSafeStatus, EthereumMasterWallet

from tests.conftest import OnFork, fork_add_balance, random_mnemonic
from tests.constants import TEST_LAUNCH_CONFIG, launch_client

BACKUP_OWNER = "0x" + "1" * 40


@pytest.fixture
def logged_in() -> bool:
    """Fixture to configure the client to be logged in."""
    return True


@pytest.fixture
def ethereum_master_wallet(
    password: str,
    tmp_path: Path,
) -> Tuple[EthereumMasterWallet, List[str]]:
    """Fixture to provide an Ethereum master wallet."""
    wallet_path = tmp_path / OPERATE / "wallets"
    wallet_path.mkdir(parents=True, exist_ok=True)
    print(wallet_path)
    return EthereumMasterWallet.new(
        password=password,
        path=wallet_path,
    )


@pytest.fixture
def client(
    client_no_account: TestClient,
    password: str,
    logged_in: bool,
    tmp_path: Path,
    ethereum_master_wallet: Tuple[EthereumMasterWallet, List[str]],
) -> TestClient:
    """Create a test client for the FastAPI app."""
    client = client_no_account
    client.post(
        url="/api/account",
        json={"password": password},
    )
    with mock.patch(
        "operate.wallet.master.EthereumMasterWallet.new",
        return_value=ethereum_master_wallet,
    ):
        client.post(
            url="/api/wallet",
            json={"ledger_type": LedgerType.ETHEREUM},
        )

    if not logged_in:
        app = create_app(home=tmp_path / OPERATE, launch=TEST_LAUNCH_CONFIG)
        client = launch_client(app)

    return client


def test_get_settings(client_no_account: TestClient) -> None:
    """Test the /api/settings endpoint."""
    response = client_no_account.get("/api/settings")
    assert response.status_code == HTTPStatus.OK, response.json()
    assert "version" in response.json()
    assert "eoa_topups" in response.json()


class TestAccountCreation:
    """Tests for POST /api/account endpoint."""

    def test_create_account_success(
        self, client_no_account: TestClient, password: str
    ) -> None:
        """Test successful account creation."""
        response = client_no_account.post(
            url="/api/account",
            json={"password": password},
        )

        assert response.status_code == HTTPStatus.OK, response.json()
        assert response.json() == {"error": None}

    def test_create_account_already_exists(
        self, client: TestClient, password: str
    ) -> None:
        """Test account creation when account already exists."""
        response = client.post(
            url="/api/account",
            json={"password": password},
        )

        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {"error": "Account already exists."}

    @pytest.mark.parametrize(
        ("password_input", "expected_error"),
        [
            ("", f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."),
            (
                "short",
                f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            ),
            (
                "1234567",
                f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            ),
            (None, f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."),
        ],
    )
    def test_create_account_invalid_password(
        self, client_no_account: TestClient, password_input: str, expected_error: str
    ) -> None:
        """Test account creation with invalid passwords."""
        response = client_no_account.post(
            url="/api/account",
            json={"password": password_input},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"error": expected_error}

    def test_create_account_minimum_valid_password(
        self, client_no_account: TestClient
    ) -> None:
        """Test account creation with minimum valid password length."""
        min_password = "a" * MIN_PASSWORD_LENGTH
        response = client_no_account.post(
            url="/api/account",
            json={"password": min_password},
        )

        assert response.status_code == HTTPStatus.OK, response.json()
        assert response.json() == {"error": None}


class TestPasswordUpdate:
    """Tests for PUT /api/account endpoint."""

    def test_update_password_with_old_password_success(
        self, client: TestClient, password: str
    ) -> None:
        """Test successful password update with old password."""
        # Runtime-assembled to avoid CodeQL hardcoded-password false positives
        new_password = "new" + "_secure" + "_password123"  # nosec
        response = client.put(
            url="/api/account",
            json={"old_password": password, "new_password": new_password},
        )

        assert response.status_code == HTTPStatus.OK, response.json()
        assert response.json() == {
            "error": None,
            "message": "Password updated successfully.",
        }

    def test_update_password_with_mnemonic_success(
        self,
        client: TestClient,
        ethereum_master_wallet: Tuple[EthereumMasterWallet, List[str]],
    ) -> None:
        """Test successful password update with mnemonic."""
        # First we need to get the mnemonic from the wallet creation
        # This test assumes the wallet was created in the client fixture
        _, mnemonic = ethereum_master_wallet
        # Runtime-assembled to avoid CodeQL hardcoded-password false positives
        new_password = "new" + "_secure" + "_password123"  # nosec

        response = client.put(
            url="/api/account",
            json={"mnemonic": " ".join(mnemonic), "new_password": new_password},
        )

        assert response.status_code == HTTPStatus.OK, response.json()

    def test_update_password_no_account(self, client_no_account: TestClient) -> None:
        """Test password update when no account exists."""
        response = client_no_account.put(
            url="/api/account",
            json={
                "old_password": "some_password",
                "new_password": "new_password123",
            },  # nosec
        )

        assert response.status_code == HTTPStatus.NOT_FOUND
        assert response.json() == {"error": "User account not found."}

    def test_update_password_invalid_old_password(self, client: TestClient) -> None:
        """Test password update with invalid old password."""
        # Runtime-assembled to avoid CodeQL hardcoded-password false positives
        new_password = "new" + "_secure" + "_password123"  # nosec
        wrong_old_password = "wrong" + "_password"  # nosec
        response = client.put(
            url="/api/account",
            json={
                "old_password": wrong_old_password,
                "new_password": new_password,
            },
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {
            "error": "Failed to update password: Password is not valid."
        }

    @pytest.mark.parametrize(
        ("new_password", "expected_error"),
        [
            (
                "",
                f"New password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            ),
            (
                "short",
                f"New password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            ),
            (
                "1234567",
                f"New password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            ),
            (
                None,
                f"New password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            ),
        ],
    )
    def test_update_password_invalid_new_password(
        self, client: TestClient, password: str, new_password: str, expected_error: str
    ) -> None:
        """Test password update with invalid new passwords."""
        response = client.put(
            url="/api/account",
            json={"old_password": password, "new_password": new_password},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"error": expected_error}

    def test_update_password_no_credentials(self, client: TestClient) -> None:
        """Test password update without providing old password or mnemonic."""
        # Runtime-assembled to avoid CodeQL hardcoded-password false positives
        new_password = "new" + "_secure" + "_password123"  # nosec
        response = client.put(
            url="/api/account",
            json={"new_password": new_password},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {
            "error": "Exactly one of 'old_password' or 'mnemonic' (seed phrase) is required."
        }

    def test_update_password_both_credentials(
        self, client: TestClient, password: str
    ) -> None:
        """Test password update with both old password and mnemonic provided."""
        mnemonic = random_mnemonic()
        # Runtime-assembled to avoid CodeQL hardcoded-password false positives
        new_password = "new" + "_secure" + "_password123"  # nosec
        response = client.put(
            url="/api/account",
            json={
                "old_password": password,
                "mnemonic": mnemonic,
                "new_password": new_password,
            },
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {
            "error": "Exactly one of 'old_password' or 'mnemonic' (seed phrase) is required."
        }

    def test_update_password_invalid_mnemonic(self, client: TestClient) -> None:
        """Test password update with invalid mnemonic."""
        invalid_mnemonic = "invalid mnemonic phrase that should not work"
        # Runtime-assembled to avoid CodeQL hardcoded-password false positives
        new_password = "new" + "_secure" + "_password123"  # nosec
        response = client.put(
            url="/api/account",
            json={"mnemonic": invalid_mnemonic, "new_password": new_password},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {
            "error": "Failed to update password: Seed phrase is not valid."
        }

    def test_update_password_minimum_valid_new_password(
        self, client: TestClient, password: str
    ) -> None:
        """Test password update with minimum valid new password length."""
        min_password = "a" * MIN_PASSWORD_LENGTH
        response = client.put(
            url="/api/account",
            json={"old_password": password, "new_password": min_password},
        )

        assert response.status_code == HTTPStatus.OK, response.json()
        assert response.json() == {
            "error": None,
            "message": "Password updated successfully.",
        }


@pytest.mark.parametrize("logged_in", [True, False])
@pytest.mark.parametrize(
    "case",
    [
        (lambda pw: pw, True),
        (lambda pw: "wrong" + pw, False),
        (lambda pw: None, False),
    ],
)
def test_get_private_key(
    client: TestClient, logged_in: bool, case: Tuple, password: str
) -> None:
    """Test the /private_key endpoint."""
    password_modifier, should_succeed = case
    password = password_modifier(password)
    response = client.post(
        url="/api/wallet/private_key",
        json={"password": password, "ledger_type": LedgerType.ETHEREUM},
    )

    if should_succeed and logged_in:
        assert response.status_code == HTTPStatus.OK, response.json()
        assert "private_key" in response.json()
    else:
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.json().get("private_key") is None


@pytest.mark.integration
class TestWalletCreateSafe(OnFork):
    """Tests for wallet-related endpoints."""

    @pytest.fixture(autouse=True)
    def _linked_backup_owner(self, client: TestClient, password: str) -> None:
        """Link the backup owner every new Safe in these tests gets."""
        response = client.put(
            "/api/wallet/safe",
            json={"chain": "all", "backup_owner": BACKUP_OWNER, "password": password},
        )
        assert response.status_code == HTTPStatus.OK

    def _assert_safe_balances(
        self,
        chain: Chain,
        safe_address: str,
        expected_balances: dict,
        native_asset_tolerance: float = 0.0,
    ) -> None:
        """Helper method to assert safe balances match expected values."""

        all_tokens = {ZERO_ADDRESS} | {
            token[chain] for token in ERC20_TOKENS.values() if chain in token
        }

        for token in all_tokens:
            if token not in expected_balances:
                expected_balances[token] = 0

        ledger_api = get_default_ledger_api(chain=chain)
        asset_addresses = set(expected_balances.keys())
        safe_balances = get_assets_balances(
            ledger_api=ledger_api,
            addresses={safe_address},
            asset_addresses=asset_addresses,
            raise_on_invalid_address=False,
        )[safe_address]

        for asset, target_amount in expected_balances.items():
            received = safe_balances.get(asset, 0)
            if asset == ZERO_ADDRESS and native_asset_tolerance > 0.0:
                min_accepted = target_amount * (1 - native_asset_tolerance)
                assert min_accepted <= received <= target_amount, (
                    f"Safe did not receive enough native ({asset}): "
                    f"got {received}, {min_accepted:.0f} <= expected <= {target_amount}."
                )
            else:
                assert received == target_amount, (
                    f"Safe did not receive correct amount for asset {asset}: "
                    f"got {received}, expected {target_amount}."
                )

    def test_create_safe_api_with_default_funds(self, client: TestClient) -> None:
        """Test creating gnosis safe via API."""

        # Step 1: Check initial wallet state (no safe yet)
        response = client.get(
            url="/api/wallet",
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data[0]["address"] is not None
        assert data[0]["ledger_type"] == LedgerType.ETHEREUM.value
        assert data[0]["safes"] == {}
        master_eoa = data[0]["address"]

        # Step 2: Fund master EOA (native + tokens)
        chain = Chain.GNOSIS
        amount_native = 10 * 10**18
        amount_olas = 100 * 10**18
        amount_usdc = 200 * 10**6

        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_native),
            token=ZERO_ADDRESS,
        )
        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_olas),
            token=OLAS[chain],
        )
        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_usdc),
            token=USDC[chain],
        )

        # Step 3: Create Safe (no initial_funds → uses DEFAULT_NEW_SAFE_FUNDS)
        response = client.post(
            "/api/wallet/safe",
            json={"chain": chain.value},
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["safe"].startswith("0x")
        safe_address = data["safe"]
        assert data["create_tx"] is not None
        assert isinstance(data["transfer_txs"], dict)
        default_initial_funds = DEFAULT_NEW_SAFE_FUNDS[chain]
        assert len(data["transfer_txs"]) == len(default_initial_funds)
        assert not data["transfer_errors"]
        assert data["status"] == CreateSafeStatus.SAFE_CREATED_TRANSFER_COMPLETED
        assert MSG_SAFE_CREATED_TRANSFER_COMPLETED in data["message"]

        # Step 4: Verify safe now appears in wallet
        response = client.get("/api/wallet")
        assert response.status_code == HTTPStatus.OK
        updated_wallet = next(w for w in response.json() if w["address"] == master_eoa)
        assert chain.value in updated_wallet["safes"]
        assert updated_wallet["safes"][chain.value] == data["safe"]

        # Step 5: Verify actual balances on Safe increased (using backend utils)
        self._assert_safe_balances(
            chain=chain,
            safe_address=safe_address,
            expected_balances=default_initial_funds,
        )

    def test_create_safe_api_with_custom_initial_funds(
        self, client: TestClient
    ) -> None:
        """Test creating Gnosis Safe via API with explicit custom initial_funds."""

        # Step 1: Check initial wallet state (no safe yet)
        response = client.get(
            url="/api/wallet",
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data[0]["address"] is not None
        assert data[0]["ledger_type"] == LedgerType.ETHEREUM.value
        assert data[0]["safes"] == {}
        master_eoa = data[0]["address"]

        # Step 2: Fund master EOA (native + tokens)
        chain = Chain.GNOSIS
        amount_native = 10 * 10**18
        amount_olas = 300 * 10**18
        amount_usdc = 600 * 10**6

        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_native),
            token=ZERO_ADDRESS,
        )
        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_olas),
            token=OLAS[chain],
        )
        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_usdc),
            token=USDC[chain],
        )

        # Step 3: Define custom initial_funds (different from defaults)
        custom_initial_funds = {
            ZERO_ADDRESS: 2 * 10**18,
            OLAS[chain]: 250 * 10**18,
            USDC[chain]: 500 * 10**6,
        }

        # Step 4: Create Safe with explicit initial_funds
        response = client.post(
            url="/api/wallet/safe",
            json={
                "chain": chain.value,
                "initial_funds": custom_initial_funds,
            },
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()

        safe_address = data["safe"]
        assert safe_address.startswith("0x")
        assert data["create_tx"] is not None
        assert isinstance(data["transfer_txs"], dict)
        assert set(data["transfer_txs"].keys()) == set(custom_initial_funds.keys())
        assert not data["transfer_errors"]
        assert data["status"] == CreateSafeStatus.SAFE_CREATED_TRANSFER_COMPLETED
        assert MSG_SAFE_CREATED_TRANSFER_COMPLETED in data["message"]

        # Step 5: Verify safe now appears in wallet
        response = client.get(url="/api/wallet")
        assert response.status_code == HTTPStatus.OK
        updated_wallet = next(w for w in response.json() if w["address"] == master_eoa)
        assert chain.value in updated_wallet["safes"]
        assert updated_wallet["safes"][chain.value] == safe_address

        # Step 6: Verify actual balances on Safe match the custom targets
        self._assert_safe_balances(
            chain=chain,
            safe_address=safe_address,
            expected_balances=custom_initial_funds,
        )

    def test_create_safe_api_with_transfer_excess_assets(
        self, client: TestClient
    ) -> None:
        """Test creating Gnosis Safe via API with explicit custom initial_funds."""

        # Step 1: Check initial wallet state (no safe yet)
        response = client.get(
            url="/api/wallet",
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data[0]["address"] is not None
        assert data[0]["ledger_type"] == LedgerType.ETHEREUM.value
        assert data[0]["safes"] == {}
        master_eoa = data[0]["address"]

        # Step 2: Fund master EOA (native + tokens)
        chain = Chain.GNOSIS
        amount_native = 10 * 10**18
        amount_olas = 300 * 10**18
        amount_usdc = 600 * 10**6

        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_native),
            token=ZERO_ADDRESS,
        )
        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_olas),
            token=OLAS[chain],
        )
        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_usdc),
            token=USDC[chain],
        )

        # Step 3: Create Safe with explicit initial_funds
        response = client.post(
            url="/api/wallet/safe",
            json={
                "chain": chain.value,
                "transfer_excess_assets": "true",
            },
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()

        # Step 5: Determine excess initial funds
        ledger_api = get_default_ledger_api(chain=chain)
        master_eoa_native_balance = get_asset_balance(
            ledger_api=ledger_api,
            address=master_eoa,
            asset_address=ZERO_ADDRESS,
        )
        assert (
            int(0.9 * DEFAULT_EOA_TOPUPS[chain][ZERO_ADDRESS])
            < master_eoa_native_balance
            <= DEFAULT_EOA_TOPUPS[chain][ZERO_ADDRESS]
        )

        excess_initial_funds = subtract_dicts(
            {
                ZERO_ADDRESS: amount_native,
                OLAS[chain]: amount_olas,
                USDC[chain]: amount_usdc,
            },
            DEFAULT_EOA_TOPUPS[chain],
        )

        safe_address = data["safe"]
        assert safe_address.startswith("0x")
        assert data["create_tx"] is not None
        assert isinstance(data["transfer_txs"], dict)
        assert set(data["transfer_txs"].keys()) == set(excess_initial_funds.keys())
        assert not data["transfer_errors"]
        assert data["status"] == CreateSafeStatus.SAFE_CREATED_TRANSFER_COMPLETED
        assert MSG_SAFE_CREATED_TRANSFER_COMPLETED in data["message"]

        # Step 4: Verify safe now appears in wallet
        response = client.get(url="/api/wallet")
        assert response.status_code == HTTPStatus.OK
        updated_wallet = next(w for w in response.json() if w["address"] == master_eoa)
        assert chain.value in updated_wallet["safes"]
        assert updated_wallet["safes"][chain.value] == safe_address

        # Step 6: Verify actual balances on Safe match the custom targets
        self._assert_safe_balances(
            chain=chain,
            safe_address=safe_address,
            expected_balances=excess_initial_funds,
            native_asset_tolerance=0.05,
        )

    def test_create_safe_with_failures_and_retries(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test creating Gnosis Safe via API with failures and retries."""

        # Step 1: Check initial wallet state (no safe yet)
        response = client.get(
            url="/api/wallet",
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data[0]["address"] is not None
        assert data[0]["ledger_type"] == LedgerType.ETHEREUM.value
        assert data[0]["safes"] == {}
        master_eoa = data[0]["address"]

        # Step 2: Fund master EOA (native + tokens)
        chain = Chain.GNOSIS
        amount_native = 10 * 10**18
        amount_olas = 300 * 10**18
        amount_usdc = 600 * 10**6

        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_native),
            token=ZERO_ADDRESS,
        )
        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_olas),
            token=OLAS[chain],
        )
        fork_add_balance(
            chain=chain,
            recipient=master_eoa,
            amount=int(amount_usdc),
            token=USDC[chain],
        )

        # Step 3: Compute expected excess before any calls
        excess_initial_funds = subtract_dicts(
            {
                ZERO_ADDRESS: amount_native,
                OLAS[chain]: amount_olas,
                USDC[chain]: amount_usdc,
            },
            DEFAULT_EOA_TOPUPS[chain],
        )

        # Step 4: First call - creation fails
        original_create_safe = EthereumMasterWallet.create_safe

        def mock_create_safe_failure(self: t.Any, **kwargs: t.Any) -> str | None:
            raise RuntimeError("Mock create_safe failure")

        monkeypatch.setattr(
            EthereumMasterWallet, "create_safe", mock_create_safe_failure
        )

        response = client.post(
            url="/api/wallet/safe",
            json={
                "chain": chain.value,
                "transfer_excess_assets": "true",
            },
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["status"] == CreateSafeStatus.SAFE_CREATION_FAILED
        assert MSG_SAFE_CREATION_FAILED in data["message"]

        monkeypatch.setattr(EthereumMasterWallet, "create_safe", original_create_safe)

        # Step 5: Second call - failure on all transfers
        original_transfer = EthereumMasterWallet.transfer

        def mock_transfer_failure_all(
            self: t.Any, to: str, amount: int, chain: Chain, asset: str, **kwargs: t.Any
        ) -> str | None:
            raise RuntimeError("Mock transfer failure")

        monkeypatch.setattr(EthereumMasterWallet, "transfer", mock_transfer_failure_all)

        response = client.post(
            url="/api/wallet/safe",
            json={
                "chain": chain.value,
                "transfer_excess_assets": "true",
            },
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        safe_address = data["safe"]
        assert safe_address.startswith("0x")
        create_tx = data["create_tx"]
        assert create_tx is not None
        assert isinstance(data["transfer_txs"], dict)
        assert USDC[chain] in data.get("transfer_errors", {})
        assert ZERO_ADDRESS in data.get("transfer_errors", {})
        assert OLAS[chain] in data.get("transfer_errors", {})
        assert len(data["transfer_txs"]) == 0
        assert data["status"] == CreateSafeStatus.SAFE_CREATED_TRANSFER_FAILED
        assert MSG_SAFE_CREATED_TRANSFER_FAILED in data["message"]

        # Step 6: Third call - failure on USDC transfer
        def mock_transfer_failure_usdc(
            self: t.Any, to: str, amount: int, chain: Chain, asset: str, **kwargs: t.Any
        ) -> str | None:
            if asset == USDC[chain]:
                raise RuntimeError("Mock USDC transfer failure")
            return original_transfer(self, to, amount, chain, asset, **kwargs)

        monkeypatch.setattr(
            EthereumMasterWallet, "transfer", mock_transfer_failure_usdc
        )

        response = client.post(
            url="/api/wallet/safe",
            json={
                "chain": chain.value,
                "transfer_excess_assets": "true",
            },
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        safe_address = data["safe"]
        assert safe_address.startswith("0x")
        create_tx = data["create_tx"]
        assert create_tx is None
        assert isinstance(data["transfer_txs"], dict)
        assert USDC[chain] in data.get("transfer_errors", {})
        assert len(data["transfer_txs"]) == len(excess_initial_funds) - 1
        assert not data.get("transfer_errors", {}).get(ZERO_ADDRESS)
        assert not data.get("transfer_errors", {}).get(OLAS[chain])
        assert data["status"] == CreateSafeStatus.SAFE_EXISTS_TRANSFER_FAILED
        assert MSG_SAFE_EXISTS_TRANSFER_FAILED in data["message"]

        # Step 7: Fourth call - USDC transfer succeeds
        monkeypatch.setattr(EthereumMasterWallet, "transfer", original_transfer)

        response = client.post(
            url="/api/wallet/safe",
            json={
                "chain": chain.value,
                "transfer_excess_assets": "true",
            },
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["safe"] == safe_address
        assert data["create_tx"] is None
        assert USDC[chain] in data["transfer_txs"]
        assert not data["transfer_errors"]
        assert data["status"] == CreateSafeStatus.SAFE_EXISTS_TRANSFER_COMPLETED
        assert MSG_SAFE_EXISTS_TRANSFER_COMPLETED in data["message"]

        # Verify balances
        self._assert_safe_balances(
            chain=chain,
            safe_address=safe_address,
            expected_balances=excess_initial_funds,
            native_asset_tolerance=0.05,
        )

        # Step 8: Fifth call - no more transfers needed (no-op)
        response = client.post(
            url="/api/wallet/safe",
            json={
                "chain": chain.value,
                "transfer_excess_assets": "true",
            },
        )
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["safe"] == safe_address
        assert data["create_tx"] is None
        assert data["transfer_txs"] == {}
        assert not data["transfer_errors"]
        assert data["status"] == CreateSafeStatus.SAFE_EXISTS_ALREADY_FUNDED
        assert MSG_SAFE_EXISTS_AND_FUNDED in data["message"]

        # Step 9: Verify safe now appears in wallet
        response = client.get(url="/api/wallet")
        assert response.status_code == HTTPStatus.OK
        updated_wallet = next(w for w in response.json() if w["address"] == master_eoa)
        assert chain.value in updated_wallet["safes"]
        assert updated_wallet["safes"][chain.value] == safe_address

        # Step 10: Verify actual balances on Safe match expected excess
        self._assert_safe_balances(
            chain=chain,
            safe_address=safe_address,
            expected_balances=excess_initial_funds,
            native_asset_tolerance=0.05,
        )


class TestFundingRunRoutes:
    """/api/funding_run routes (no network: quoting is mocked where reached)."""

    RUN_JSON = {"id": "fr-x", "status": "AWAITING_DEPOSIT"}

    def test_routes_require_login(self, tmp_path: Path, password: str) -> None:
        """Every route answers 401 before login (signing needs the keystore)."""
        client = launch_client(
            create_app(home=tmp_path / OPERATE, launch=TEST_LAUNCH_CONFIG)
        )
        client.post(url="/api/account", json={"password": password})
        client = launch_client(
            create_app(home=tmp_path / OPERATE, launch=TEST_LAUNCH_CONFIG)
        )
        for method, url in (
            ("get", "/api/funding_run/sources"),
            ("post", "/api/funding_run"),
            ("get", "/api/funding_run/active"),
            ("get", "/api/funding_run/completed_onboard?service_config_id=sc-1"),
            ("post", "/api/funding_run/fr-x/refresh_quote"),
            ("post", "/api/funding_run/fr-x/retry"),
            ("delete", "/api/funding_run/fr-x"),
        ):
            response = getattr(client, method)(url)
            assert response.status_code == HTTPStatus.UNAUTHORIZED, url

    def test_sources_lists_v1_matrix(self, client: TestClient) -> None:
        """The source matrix is served from FUNDING_SOURCES."""
        response = client.get("/api/funding_run/sources")
        assert response.status_code == HTTPStatus.OK
        sources = response.json()["sources"]
        assert sources["gnosis"] == [ZERO_ADDRESS]
        assert sources["robinhood"] == [ZERO_ADDRESS]
        assert sources["base"] == [ZERO_ADDRESS, USDC[Chain.BASE]]
        assert set(sources) == {
            "ethereum",
            "base",
            "optimism",
            "polygon",
            "arbitrum_one",
            "gnosis",
            "robinhood",
        }

    def test_active_is_null_without_runs(self, client: TestClient) -> None:
        """No run yet: null."""
        response = client.get("/api/funding_run/active")
        assert response.status_code == HTTPStatus.OK
        assert response.json() is None

    def test_completed_onboard_requires_a_service_config_id(
        self, client: TestClient
    ) -> None:
        """Asking about no service is a 400."""
        response = client.get("/api/funding_run/completed_onboard")
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"error": "Invalid funding run request."}

    def test_completed_onboard_passes_every_service_config_id(
        self, client: TestClient
    ) -> None:
        """Repeated service_config_id parameters reach the manager as one batch."""
        runs = [{"service_config_id": "sc-1", "run_id": "fr-x", "finished_at": 1}]
        with mock.patch(
            "operate.cli.FundingRunManager.completed_onboard_runs", return_value=runs
        ) as completed_onboard_runs:
            response = client.get(
                "/api/funding_run/completed_onboard",
                params=[("service_config_id", "sc-1"), ("service_config_id", "sc-2")],
            )
        assert response.status_code == HTTPStatus.OK
        assert response.json() == {"runs": runs}
        completed_onboard_runs.assert_called_once_with(["sc-1", "sc-2"])

    def test_completed_onboard_is_empty_without_runs(self, client: TestClient) -> None:
        """No run yet: an empty list."""
        response = client.get(
            "/api/funding_run/completed_onboard", params={"service_config_id": "sc-1"}
        )
        assert response.status_code == HTTPStatus.OK
        assert response.json() == {"runs": []}

    @pytest.mark.parametrize(
        "body",
        [
            {
                "mode": "onboard",
                "source": {"chain": "base", "token": USDC[Chain.BASE]},
                "destination": {"chain": "polygon"},
                "service_config_id": "sc-1",
                "backup_owner": "0x" + "1" * 40,
            },
            {
                "mode": "deposit",
                "source": {"chain": "gnosis", "token": ZERO_ADDRESS},
                "destination": {"chain": "polygon"},
                "deposit_amounts": {OLAS[Chain.POLYGON]: "5"},
            },
            {
                "mode": "signer_gas",
                "source": {"chain": "base", "token": ZERO_ADDRESS},
                "destination": {"chain": "polygon"},
            },
        ],
    )
    def test_create_passes_request_through(
        self, client: TestClient, body: t.Dict
    ) -> None:
        """Each mode's body reaches create_run and the run object comes back."""
        with (
            mock.patch(
                "operate.cli.FundingRunManager.create_run", return_value=mock.Mock()
            ) as create_run,
            mock.patch(
                "operate.cli.FundingRunManager.run_json", return_value=self.RUN_JSON
            ),
        ):
            response = client.post("/api/funding_run", json=body)

        assert response.status_code == HTTPStatus.OK
        assert response.json() == self.RUN_JSON
        create_run.assert_called_once_with(
            mode=body["mode"],
            source_chain=body["source"]["chain"],
            source_token=body["source"]["token"],
            destination_chain=body["destination"]["chain"],
            service_config_id=body.get("service_config_id"),
            deposit_amounts=body.get("deposit_amounts"),
            backup_owner=body.get("backup_owner"),
        )

    def test_create_accepts_required_token_as_exact_safe_deposit(
        self, client: TestClient
    ) -> None:
        """A single pUSD target on Polygon is funded with pUSD, straight into the Safe."""
        safe = "0x" + "b" * 40
        wallet = mock.Mock(address="0x" + "a" * 40, safes={Chain.POLYGON: safe})
        wallet.get_balance.return_value = 0
        pusd = PUSD[Chain.POLYGON]
        with (
            mock.patch("operate.cli.FundingRunManager._wallet", return_value=wallet),
            mock.patch(
                "operate.funding_run.manager.get_asset_decimals", return_value=6
            ),
        ):
            response = client.post(
                "/api/funding_run",
                json={
                    "mode": "deposit",
                    "source": {"chain": "polygon", "token": pusd.lower()},
                    "destination": {"chain": "polygon"},
                    "deposit_amounts": {pusd: "10"},
                },
            )

        assert response.status_code == HTTPStatus.OK
        body = response.json()
        assert body["quote"]["exact"] is True
        assert body["quote"]["required_amount"] == "10"
        assert body["source"]["token"] == pusd
        assert body["source"]["deposit_address"] == safe
        assert [step["kind"] for step in body["steps"]] == ["RECEIVE"]

    @pytest.mark.parametrize(
        "body",
        [
            {
                "mode": "deposit",
                "source": {"chain": "celo", "token": ZERO_ADDRESS},
                "destination": {"chain": "polygon"},
                "deposit_amounts": {ZERO_ADDRESS: "1"},
            },
            {
                "mode": "deposit",
                "source": {"chain": "gnosis", "token": USDC[Chain.GNOSIS]},
                "destination": {"chain": "polygon"},
                "deposit_amounts": {ZERO_ADDRESS: "1"},
            },
            {
                # The required-token source needs a single required token.
                "mode": "deposit",
                "source": {"chain": "polygon", "token": PUSD[Chain.POLYGON]},
                "destination": {"chain": "polygon"},
                "deposit_amounts": {PUSD[Chain.POLYGON]: "1", ZERO_ADDRESS: "1"},
            },
            {
                "mode": "deposit",
                "source": {"chain": "base", "token": ZERO_ADDRESS},
                "destination": {"chain": "polygon"},
            },
            {
                "mode": "onboard",
                "source": {"chain": "base", "token": ZERO_ADDRESS},
                "destination": {"chain": "polygon"},
            },
        ],
    )
    def test_create_rejects_invalid_requests(
        self, client: TestClient, body: t.Dict
    ) -> None:
        """Unsupported sources and missing mode fields are 400s."""
        response = client.post("/api/funding_run", json=body)
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json()["error"]

    @pytest.mark.parametrize(
        "body",
        [
            [1],
            {
                "mode": "signer_gas",
                "source": "base",
                "destination": {"chain": "polygon"},
            },
            {
                "mode": "signer_gas",
                "source": {"chain": "base", "token": ZERO_ADDRESS},
                "destination": ["polygon"],
            },
            {
                "mode": "deposit",
                "source": {"chain": "gnosis", "token": ZERO_ADDRESS},
                "destination": {"chain": "polygon"},
                "deposit_amounts": [1],
            },
        ],
    )
    def test_create_rejects_malformed_bodies(
        self, client: TestClient, body: t.Any
    ) -> None:
        """Wrongly shaped bodies are 400s, not 500s."""
        response = client.post("/api/funding_run", json=body)
        assert response.status_code == HTTPStatus.BAD_REQUEST

    def test_error_body_does_not_echo_exception_text(self, client: TestClient) -> None:
        """Refusals carry a fixed message; the exception detail stays in the log."""
        from operate.funding_run.manager import (  # pylint: disable=import-outside-toplevel
            FundingRunError,
        )

        with mock.patch(
            "operate.cli.FundingRunManager.create_run",
            side_effect=FundingRunError("provider detail 0xdeadbeef"),
        ):
            response = client.post(
                "/api/funding_run",
                json={
                    "mode": "signer_gas",
                    "source": {"chain": "base", "token": ZERO_ADDRESS},
                    "destination": {"chain": "polygon"},
                },
            )
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"error": "Invalid funding run request."}

    @pytest.mark.parametrize(
        ("error", "status", "message"),
        [
            pytest.param(
                BackupOwnerNotLinkedError("0xabc is on no existing Safe."),
                HTTPStatus.BAD_REQUEST,
                "Invalid funding run request.",
                id="not_linked",
            ),
            pytest.param(
                BackupOwnerCheckFailedError("rpc detail"),
                HTTPStatus.SERVICE_UNAVAILABLE,
                BackupOwnerCheckFailedError.public_message,
                id="check_failed",
            ),
        ],
    )
    def test_create_backup_owner_refusal_carries_error_code(
        self,
        client: TestClient,
        error: BackupOwnerError,
        status: HTTPStatus,
        message: str,
    ) -> None:
        """A refused backup owner keeps the fixed text per status and adds its code."""
        with mock.patch("operate.cli.FundingRunManager.create_run", side_effect=error):
            response = client.post(
                "/api/funding_run",
                json={
                    "mode": "onboard",
                    "source": {"chain": "base", "token": ZERO_ADDRESS},
                    "destination": {"chain": "polygon"},
                    "service_config_id": "sc-1",
                },
            )
        assert response.status_code == status
        assert response.json() == {"error": message, "error_code": error.error_code}

    def test_create_conflict_is_409(self, client: TestClient) -> None:
        """A second run while one is processing is refused."""
        from operate.funding_run.manager import (  # pylint: disable=import-outside-toplevel
            FundingRunConflictError,
        )

        with mock.patch(
            "operate.cli.FundingRunManager.create_run",
            side_effect=FundingRunConflictError("Funding run fr-1 is PROCESSING."),
        ):
            response = client.post(
                "/api/funding_run",
                json={
                    "mode": "signer_gas",
                    "source": {"chain": "base", "token": ZERO_ADDRESS},
                    "destination": {"chain": "polygon"},
                },
            )
        assert response.status_code == HTTPStatus.CONFLICT

    @pytest.mark.parametrize(
        ("method", "suffix"),
        [("post", "/refresh_quote"), ("post", "/retry"), ("delete", "")],
    )
    def test_unknown_run_is_404(
        self, client: TestClient, method: str, suffix: str
    ) -> None:
        """Unknown run ids are 404s on every run route."""
        response = getattr(client, method)(
            f"/api/funding_run/fr-00000000-0000-0000-0000-000000000000{suffix}"
        )
        assert response.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.parametrize(
        ("method", "suffix", "action", "args"),
        [
            ("post", "/refresh_quote", "refresh_quote", ()),
            ("post", "/retry", "retry", (None,)),
            ("delete", "", "cancel", ()),
        ],
    )
    def test_run_actions_delegate_and_map_409(
        self,
        client: TestClient,
        method: str,
        suffix: str,
        action: str,
        args: t.Tuple[None, ...],
    ) -> None:
        """Each action calls the manager; a wrong state is a 409."""
        from operate.funding_run.manager import (  # pylint: disable=import-outside-toplevel
            FundingRunConflictError,
        )

        url = f"/api/funding_run/fr-x{suffix}"
        with (
            mock.patch(
                f"operate.cli.FundingRunManager.{action}", return_value=mock.Mock()
            ) as call,
            mock.patch(
                "operate.cli.FundingRunManager.run_json", return_value=self.RUN_JSON
            ),
        ):
            response = getattr(client, method)(url)
            assert response.status_code == HTTPStatus.OK
            assert response.json() == self.RUN_JSON
            call.assert_called_once_with("fr-x", *args)
            call.side_effect = FundingRunConflictError("wrong state")
            assert getattr(client, method)(url).status_code == HTTPStatus.CONFLICT

    def test_retry_passes_the_accepted_amount_on(self, client: TestClient) -> None:
        """The amount reaches the manager as sent."""
        with (
            mock.patch("operate.cli.FundingRunManager.retry") as retry,
            mock.patch(
                "operate.cli.FundingRunManager.run_json", return_value=self.RUN_JSON
            ),
        ):
            response = client.post(
                "/api/funding_run/fr-x/retry", json={"accepted_amount": "15"}
            )
        assert response.status_code == HTTPStatus.OK
        retry.assert_called_once_with("fr-x", "15")

    @pytest.mark.parametrize(
        "body", [b"not json", b"[]", b"null", b'{"accepted_amount": "1.5"}']
    )
    def test_retry_rejects_a_bad_body(self, client: TestClient, body: bytes) -> None:
        """A body that is no object, or an amount that is no whole number, is a 400."""
        response = client.post(
            "/api/funding_run/fr-x/retry",
            content=body,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"error": "Invalid funding run request."}

    def test_create_rejects_non_json_body(self, client: TestClient) -> None:
        """A body that is not JSON at all is a 400, not a 500."""
        response = client.post(
            "/api/funding_run",
            content=b"not json",
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"error": "Invalid funding run request."}

    @pytest.mark.parametrize(
        ("method", "url", "target", "body"),
        [
            (
                "post",
                "/api/funding_run",
                "create_run",
                {
                    "mode": "signer_gas",
                    "source": {"chain": "base", "token": ZERO_ADDRESS},
                    "destination": {"chain": "polygon"},
                },
            ),
            ("get", "/api/funding_run/active", "active_run", None),
            (
                "get",
                "/api/funding_run/completed_onboard?service_config_id=sc-1",
                "completed_onboard_runs",
                None,
            ),
        ],
    )
    def test_unexpected_error_is_500_without_detail(
        self,
        client: TestClient,
        method: str,
        url: str,
        target: str,
        body: t.Optional[t.Dict],
    ) -> None:
        """An unexpected exception is a 500 with a fixed body; its text is not echoed."""
        kwargs = {"json": body} if body is not None else {}
        with mock.patch(
            f"operate.cli.FundingRunManager.{target}",
            side_effect=RuntimeError("secret detail"),
        ):
            response = getattr(client, method)(url, **kwargs)
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert response.json() == {
            "error": "Funding run failed. Please check the logs."
        }
        assert "secret detail" not in response.text
