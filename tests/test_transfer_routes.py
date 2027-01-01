"""What the routes that move funds answer, from the request to the sent transactions."""

import logging
import threading
import typing as t
from http import HTTPStatus
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from autonomy.chain.exceptions import TxNotConfirmedError
from fastapi.testclient import TestClient
from web3 import Web3

from operate.constants import TRANSFER_EVENT_TOPIC, ZERO_ADDRESS
from operate.exceptions import InsufficientFundsException
from operate.ledger.profiles import DEFAULT_EOA_TOPUPS, DUST, OLAS, USDC
from operate.operate_http.transfer_result import MSG_OUTCOME_UNKNOWN
from operate.operate_types import Chain, OnChainState
from operate.services.funding_manager import FundingManager
from operate.services.manage import ServiceManager
from operate.services.protocol import GnosisSafeTransaction, StakingState
from operate.utils.transactions import confirm
from operate.wallet.master import EthereumMasterWallet

from tests.constants import launch_client
from tests.test_cli_unit import _make_mock_operate, _open_app

# pylint: disable=protected-access,redefined-outer-name,too-many-instance-attributes

MASTER_EOA = Web3.to_checksum_address("0x" + "a1" * 20)
MASTER_SAFE = Web3.to_checksum_address("0x" + "b2" * 20)
BASE_SAFE = Web3.to_checksum_address("0x" + "b3" * 20)
AGENT_EOA = Web3.to_checksum_address("0x" + "c4" * 20)
AGENT_SAFE = Web3.to_checksum_address("0x" + "d5" * 20)
USER = Web3.to_checksum_address("0x" + "e6" * 20)
STAKING = "0x" + "f7" * 20
GNOSIS_OLAS = OLAS[Chain.GNOSIS]
GNOSIS_USDC = USDC[Chain.GNOSIS]
ETHER = 10**18
FEE = 10**14
BOND = 50 * ETHER
GAS_ERROR = "insufficient funds for gas * price + value"
SERVICE = "/api/v2/service/sc-1"
ROUTES = ("withdraw", "decommission", "withdraw_safe", "fund")

Mined = t.Callable[[], None]


class FakeChain:
    """Balances and contract state, and what happens to each transaction that is sent."""

    def __init__(self) -> None:
        """Start with a funded Pearl Safe and an unstaked agent."""
        self.balances: t.Dict[t.Tuple[str, str], int] = {
            (MASTER_SAFE, ZERO_ADDRESS): 5 * ETHER,
            (MASTER_SAFE, GNOSIS_OLAS): 100 * ETHER,
            (MASTER_EOA, ZERO_ADDRESS): ETHER,
            (BASE_SAFE, ZERO_ADDRESS): 5 * ETHER,
            (AGENT_SAFE, ZERO_ADDRESS): 2 * ETHER,
            (AGENT_SAFE, GNOSIS_OLAS): 10 * ETHER,
            (AGENT_EOA, ZERO_ADDRESS): ETHER,
        }
        # One entry per transaction, in order; the rest are mined.
        # "refused" is never sent. A callable runs, then the transaction is mined.
        self.script: t.List[t.Union[str, Mined]] = []
        self.sent: t.List[str] = []
        self.owners = [AGENT_EOA]
        self.reverting: t.Set[str] = set()
        self.state = OnChainState.DEPLOYED
        self.staking_program: t.Optional[str] = None
        self.claimable = False
        self.can_unstake = True
        self.logs: t.List[t.Dict] = []

    def balance(self, ledger_api: t.Any, asset_address: str, address: str) -> int:
        """The balance of an account, on any chain."""
        return self.balances.get((address, asset_address), 0)

    def simulate(self, ledger_api: t.Any, safe: str, tx: t.Dict) -> t.Optional[str]:
        """Why a call reverts, if it does."""
        return "execution reverted" if tx["to"] in self.reverting else None

    def settler(self, **kwargs: t.Any) -> MagicMock:
        """A ``TxSettler`` that follows the script."""
        settler = MagicMock(crypto=kwargs["crypto"])

        def _transact() -> MagicMock:
            step = self.script.pop(0) if self.script else "mined"
            if step == "refused":
                raise ValueError(GAS_ERROR)
            settler.tx_hash = f"0x{len(self.sent) + 1}"
            self.sent.append(settler.tx_hash)
            settler.tx_receipt = {
                "status": 0 if step == "reverted" else 1,
                "gasUsed": FEE,
                "effectiveGasPrice": 1,
                "logs": self.logs,
            }

            def _settle() -> MagicMock:
                if step == "lost":
                    raise TxNotConfirmedError("no receipt", tx_hash=settler.tx_hash)
                if callable(step):
                    step()
                return settler

            settler.settle.side_effect = _settle
            return settler

        settler.transact.side_effect = _transact
        return settler

    def unbonded(self) -> None:
        """The state after terminating and unbonding."""
        self.state = OnChainState.PRE_REGISTRATION


class Pearl(t.NamedTuple):
    """A client of the real routes, on a fake chain."""

    client: TestClient
    chain: FakeChain
    wallet: EthereumMasterWallet
    funding: FundingManager
    services: ServiceManager

    def send(self, route: str, **overrides: t.Any) -> t.Tuple[int, t.Dict[str, t.Any]]:
        """Call one of ``ROUTES`` with a request that succeeds, unless overridden."""
        path, body = {
            "withdraw": (
                "/api/wallet/withdraw",
                {
                    "password": "pass",  # nosec B105
                    "to": USER,
                    "withdraw_assets": {"gnosis": {GNOSIS_OLAS: str(ETHER)}},
                },
            ),
            "decommission": (f"{SERVICE}/terminate_and_withdraw", {}),
            "withdraw_safe": (
                f"{SERVICE}/withdraw_safe",
                {"amounts": {"gnosis": {GNOSIS_OLAS: str(ETHER)}}},
            ),
            "fund": (
                f"{SERVICE}/fund",
                {"gnosis": {AGENT_SAFE: {GNOSIS_OLAS: str(ETHER)}}},
            ),
        }[route]
        response = self.client.post(path, json={**body, **overrides})
        return response.status_code, response.json()

    def only_the_bond_is_due(self) -> None:
        """Leave the agent empty, so that decommissioning is one transaction."""
        for account in (AGENT_SAFE, AGENT_EOA):
            for token in (ZERO_ADDRESS, GNOSIS_OLAS):
                self.chain.balances[(account, token)] = 0


def _rows(body: t.Dict[str, t.Any]) -> t.Dict[str, t.Optional[str]]:
    return {row["token"]: row["tx_hash"] for row in body["transfers"]}


def _chain_config(chain: Chain) -> MagicMock:
    config = MagicMock()
    config.ledger_config.chain = chain
    config.ledger_config.rpc = "http://rpc"
    config.chain_data.token = 7
    config.chain_data.multisig = AGENT_SAFE
    config.chain_data.user_params.fund_requirements = {ZERO_ADDRESS: MagicMock(agent=0)}
    return config


@pytest.fixture
def pearl(tmp_path: Path) -> t.Iterator[Pearl]:
    """The app with real managers and wallet; only the chain is fake."""
    chain = FakeChain()
    wallet = EthereumMasterWallet(
        path=tmp_path,
        address=MASTER_EOA,
        safes={Chain.GNOSIS: MASTER_SAFE, Chain.BASE: BASE_SAFE},
        safe_chains=[Chain.GNOSIS, Chain.BASE],
    )
    wallet._crypto = MagicMock(address=MASTER_EOA)

    def _ledger(chain_: Chain) -> MagicMock:
        api = MagicMock(_chain_id=chain_.id)
        api.get_balance.side_effect = lambda address, **_: chain.balances.get(
            (address, ZERO_ADDRESS), 0
        )
        return api

    def _wallet_balance(
        chain: Chain, asset: str = ZERO_ADDRESS, from_safe: bool = True, **_: t.Any
    ) -> int:
        owner = wallet.safes[chain] if from_safe else MASTER_EOA
        return fake.balances.get((owner, asset), 0)

    fake = chain
    ledgers = {chain_: _ledger(chain_) for chain_ in (Chain.GNOSIS, Chain.BASE)}
    ledger_api = ledgers[Chain.GNOSIS]

    wallets = MagicMock()
    wallets.__iter__.side_effect = lambda: iter([wallet])
    wallets.load.return_value = wallet
    keys = MagicMock()
    keys.get_crypto_instance.return_value = MagicMock(address=AGENT_EOA)
    logger = logging.getLogger("test")
    funding = FundingManager(keys, wallets, logger)
    services = ServiceManager(tmp_path / "services", keys, wallets, funding, logger)
    services.setup()

    service = MagicMock(service_config_id="sc-1", agent_addresses=[AGENT_EOA])
    service.chain_configs = {"gnosis": _chain_config(Chain.GNOSIS)}

    sftxb = MagicMock(ledger_api=ledger_api)
    sftxb.new_tx.side_effect = lambda **_: GnosisSafeTransaction(
        ledger_api=ledger_api,
        crypto=wallet._crypto,
        chain_type=Chain.GNOSIS,
        safe=MASTER_SAFE,
    )
    sftxb.info.side_effect = lambda **_: {
        "service_state": chain.state,
        "multisig": AGENT_SAFE,
    }
    sftxb.can_unstake.side_effect = lambda **_: chain.can_unstake
    sftxb.staking_status.return_value = StakingState.STAKED
    sftxb.staking_rewards_claimable.side_effect = lambda **_: chain.claimable
    sftxb.get_staking_params.return_value = {"staking_token": GNOSIS_OLAS}
    sftxb.get_service_safe_owners.side_effect = lambda **_: chain.owners

    def _swap(**_: t.Any) -> None:
        settler = chain.settler(crypto=MagicMock(address=AGENT_EOA))
        confirm(settler.transact(), Chain.GNOSIS)
        chain.owners = [MASTER_SAFE]

    sftxb.swap.side_effect = _swap

    contracts = MagicMock()
    contracts.multisend.get_tx_data.return_value = {"data": "0x00"}
    contracts.erc20.get_instance.side_effect = lambda ledger_api, contract_address: (
        MagicMock(
            **{
                "encode_abi.return_value": "0xa9059cbb",
                "functions.balanceOf.side_effect": lambda address: MagicMock(
                    call=lambda: chain.balances.get((address, contract_address), 0)
                ),
            }
        )
    )
    contracts.gnosis_safe.get_instance().functions.nonce().call.return_value = 3
    token_utility = contracts.service_registry_token_utility.get_instance().functions
    token_utility.mapServiceIdTokenDeposit().call.return_value = (
        GNOSIS_OLAS,
        BOND // 2,
    )
    token_utility.getOperatorBalance().call.side_effect = lambda: (
        0 if chain.state == OnChainState.PRE_REGISTRATION else BOND // 2
    )

    operate = _make_mock_operate()
    operate.password = "pass"  # nosec B105
    operate.user_account = MagicMock()
    operate.user_account.is_valid.side_effect = (
        lambda password: password == operate.password
    )
    operate.wallet_manager = wallets
    operate.funding_manager = funding
    operate.service_manager.return_value = services
    funding.funding_job = operate.funding_run_manager.run_job  # type: ignore[method-assign]

    stack, app, _, _ = _open_app(operate)
    with stack:
        for module in ("utils.gnosis", "wallet.master", "services.protocol"):
            stack.enter_context(
                patch(f"operate.{module}.TxSettler", side_effect=chain.settler)
            )
        for module in ("utils.gnosis", "services.funding_manager", "services.manage"):
            stack.enter_context(
                patch(f"operate.{module}.get_asset_balance", side_effect=chain.balance)
            )
            stack.enter_context(
                patch(f"operate.{module}.registry_contracts", contracts)
            )
        for target, name, mock in (
            (wallet, "get_balance", _wallet_balance),
            (wallet, "ledger_api", lambda chain, **_: ledgers[chain]),
            (services, "load", lambda **_: service),
            (services, "exists", lambda service_config_id: service_config_id == "sc-1"),
            (services, "get_all_services", lambda: ([], [])),
            (services, "get_eth_safe_tx_builder", lambda **_: sftxb),
            (
                services,
                "_get_current_staking_program",
                lambda service, chain: fake.staking_program,
            ),
            (services, "_is_recovery_module_enabled", lambda *_: True),
        ):
            stack.enter_context(patch.object(target, name, side_effect=mock))
        for target_name, fake_function in (
            ("utils.gnosis.simulate_safe_sub_tx", chain.simulate),
            ("utils.gnosis.estimate_transfer_tx_fee", lambda **_: FEE),
            ("wallet.master.estimate_transfer_tx_fee", lambda **_: FEE),
            ("wallet.master.gas_fees_spent_in_tx", lambda **_: FEE),
            ("wallet.master.get_asset_balance", chain.balance),
            ("services.funding_manager.estimate_transfer_tx_fee", lambda **_: FEE),
            (
                "services.funding_manager.make_chain_ledger_api",
                lambda chain, **_: ledgers[chain],
            ),
            ("services.funding_manager.get_owners", lambda **_: chain.owners),
            ("services.funding_manager.EthSafeTxBuilder", lambda **_: sftxb),
            ("services.manage.get_staking_contract", lambda **_: STAKING),
        ):
            stack.enter_context(
                patch(f"operate.{target_name}", side_effect=fake_function)
            )
        with launch_client(app, raise_server_exceptions=False) as client:
            yield Pearl(client, chain, wallet, funding, services)


# ---------------------------------------------------------------------------
# Every route
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_everything_mined_is_sent(pearl: Pearl, route: str) -> None:
    """Every token that was due has the hash of its transaction."""
    status, body = pearl.send(route)

    assert status == HTTPStatus.OK
    assert body["outcome"] == "sent"
    assert body["error"] is None
    assert _rows(body)[GNOSIS_OLAS] == "0x1"
    assert None not in _rows(body).values()
    assert all(row["chain"] == "gnosis" for row in body["transfers"])


@pytest.mark.parametrize("route", ROUTES)
def test_no_receipt_is_unknown_and_sent_once(pearl: Pearl, route: str) -> None:
    """The connection breaks after the send: one payment, its hash, and no claim either way."""
    if route == "decommission":
        pearl.only_the_bond_is_due()
    pearl.chain.script = ["lost"]

    status, body = pearl.send(route)

    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert body == {
        "outcome": "unknown",
        "error": MSG_OUTCOME_UNKNOWN,
        "transfers": [{"chain": "gnosis", "token": GNOSIS_OLAS, "tx_hash": "0x1"}],
    }
    assert pearl.chain.sent == ["0x1"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("tokens", [1, 2])
def test_only_transaction_reverts(pearl: Pearl, route: str, tokens: int) -> None:
    """Nothing moved: no hash, whether the batch has one transfer or two."""
    amounts = dict([(GNOSIS_OLAS, str(ETHER)), (ZERO_ADDRESS, str(ETHER))][:tokens])
    overrides: t.Dict[str, t.Any] = {
        "withdraw": {"withdraw_assets": {"gnosis": amounts}},
        "decommission": {},
        "withdraw_safe": {"amounts": {"gnosis": amounts}},
        "fund": {"gnosis": {AGENT_SAFE: amounts}},
    }[route]
    pearl.chain.script = ["reverted"]

    status, body = pearl.send(route, **overrides)

    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert body["outcome"] == "not_sent"
    assert set(_rows(body).values()) == {None}
    assert pearl.chain.sent == ["0x1"]


@pytest.mark.parametrize("route", ROUTES)
def test_signer_without_gas_gets_the_gas_fields(pearl: Pearl, route: str) -> None:
    """Refused before anything was sent, so topping up and retrying is safe."""
    pearl.chain.script = ["refused"]

    status, body = pearl.send(route)

    assert status == HTTPStatus.BAD_REQUEST
    assert body["outcome"] == "not_sent"
    assert body["error"].endswith("due to insufficient funds.")
    assert body["error_code"] == "INSUFFICIENT_SIGNER_GAS"
    assert body["chain"] == "gnosis"
    assert body["prefill_amount_wei"] == str(
        DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS]
    )
    assert pearl.chain.sent == []


@pytest.mark.parametrize("route", ROUTES)
def test_not_logged_in_is_not_sent(pearl: Pearl, route: str) -> None:
    """A refusal before the action says so too."""
    app = t.cast(t.Any, pearl.client.app)
    app.state.operate.password = None

    status, body = pearl.send(route)

    assert status == HTTPStatus.UNAUTHORIZED
    assert body == {
        "outcome": "not_sent",
        "error": "User not logged in.",
        "transfers": [],
    }


@pytest.mark.parametrize(
    ("path", "request_body", "status"),
    [
        ("/api/wallet/withdraw", b'{"password": "wrong"}', HTTPStatus.UNAUTHORIZED),
        ("/api/wallet/withdraw", b"not json", HTTPStatus.UNAUTHORIZED),
        (
            "/api/v2/service/sc-2/terminate_and_withdraw",
            b"{}",
            HTTPStatus.NOT_FOUND,
        ),
        ("/api/v2/service/sc-2/withdraw_safe", b"{}", HTTPStatus.NOT_FOUND),
        ("/api/v2/service/sc-2/fund", b"{}", HTTPStatus.NOT_FOUND),
        ("/api/v2/service/a.b/fund", b"{}", HTTPStatus.BAD_REQUEST),
        (f"{SERVICE}/withdraw_safe", b"not json", HTTPStatus.BAD_REQUEST),
        (f"{SERVICE}/withdraw_safe", b"[]", HTTPStatus.BAD_REQUEST),
        (f"{SERVICE}/withdraw_safe", b'{"amounts": []}', HTTPStatus.BAD_REQUEST),
        (
            f"{SERVICE}/withdraw_safe",
            b'{"amounts": {"gnosis": 1}}',
            HTTPStatus.BAD_REQUEST,
        ),
        (f"{SERVICE}/fund", b"not json", HTTPStatus.BAD_REQUEST),
        (f"{SERVICE}/fund", b"[]", HTTPStatus.INTERNAL_SERVER_ERROR),
        (f"{SERVICE}/fund", b'{"nochain": {}}', HTTPStatus.BAD_REQUEST),
    ],
)
def test_early_refusals_are_not_sent(
    pearl: Pearl, path: str, request_body: bytes, status: HTTPStatus
) -> None:
    """Wrong password, unknown agent and invalid bodies keep their status."""
    response = pearl.client.post(path, content=request_body)

    assert response.status_code == status
    body = response.json()
    assert body["outcome"] == "not_sent"
    assert body["error"]
    assert body["transfers"] == []
    assert pearl.chain.sent == []


# ---------------------------------------------------------------------------
# Withdrawal
# ---------------------------------------------------------------------------


def _withdraw(pearl: Pearl, **amounts: int) -> t.Tuple[int, t.Dict[str, t.Any]]:
    tokens = {"olas": GNOSIS_OLAS, "usdc": GNOSIS_USDC, "native": ZERO_ADDRESS}
    return pearl.send(
        "withdraw",
        withdraw_assets={
            "gnosis": {tokens[name]: str(amount) for name, amount in amounts.items()}
        },
    )


@pytest.mark.parametrize("failure", ["refused", "reverted"])
def test_signer_transaction_fails_after_the_safe_one(
    pearl: Pearl, failure: str
) -> None:
    """The first token keeps its hash. No gas fields: a retry could pay twice."""
    pearl.chain.balances[(MASTER_EOA, GNOSIS_USDC)] = 7
    pearl.chain.script = ["mined", failure]

    status, body = _withdraw(pearl, olas=ETHER, usdc=7)

    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert set(body) == {"outcome", "error", "transfers"}
    assert body["outcome"] == "unknown"
    assert _rows(body) == {GNOSIS_OLAS: "0x1", GNOSIS_USDC: None}


def test_token_split_over_safe_and_signer_second_part_fails(pearl: Pearl) -> None:
    """Half an amount gets no link."""
    pearl.chain.balances[(MASTER_EOA, GNOSIS_OLAS)] = 5 * ETHER
    pearl.chain.script = ["mined", "refused"]

    _, body = _withdraw(pearl, olas=105 * ETHER)

    assert body["outcome"] == "unknown"
    assert _rows(body) == {GNOSIS_OLAS: None}


@pytest.mark.parametrize(
    ("in_signer", "tx_hash"), [(5 * ETHER, "0x1"), (500 * ETHER, "0x2")]
)
def test_token_split_over_safe_and_signer_links_the_larger_part(
    pearl: Pearl, in_signer: int, tx_hash: str
) -> None:
    """Both parts arrived: one link, to the larger one."""
    pearl.chain.balances[(MASTER_EOA, GNOSIS_OLAS)] = in_signer

    status, body = _withdraw(pearl, olas=100 * ETHER + in_signer)

    assert status == HTTPStatus.OK
    assert _rows(body) == {GNOSIS_OLAS: tx_hash}


def test_reading_the_gas_used_fails_after_the_batch(pearl: Pearl) -> None:
    """The batch went out, so its hash is in the reply."""
    with patch(
        "operate.wallet.master.gas_fees_spent_in_tx", side_effect=OSError("rpc down")
    ):
        _, body = _withdraw(pearl, olas=ETHER, native=5 * ETHER + ETHER // 2)

    assert body["outcome"] == "unknown"
    assert _rows(body) == {GNOSIS_OLAS: "0x1", ZERO_ADDRESS: None}


def test_gas_used_is_only_read_if_it_matters(pearl: Pearl) -> None:
    """Without a native rest to pay from the signer, a failing read breaks nothing."""
    with patch(
        "operate.wallet.master.gas_fees_spent_in_tx", side_effect=OSError("rpc down")
    ):
        status, body = _withdraw(pearl, olas=ETHER, native=ETHER)

    assert status == HTTPStatus.OK
    assert _rows(body) == {GNOSIS_OLAS: "0x1", ZERO_ADDRESS: "0x1"}


@pytest.mark.parametrize("above", [0, DUST[Chain.GNOSIS]])
def test_withdrawing_all_native_is_sent(pearl: Pearl, above: int) -> None:
    """Fees, and the dust that a request may exceed the balance by, aren't missing money."""

    def _pay_fee() -> None:
        pearl.chain.balances[(MASTER_EOA, ZERO_ADDRESS)] -= FEE

    pearl.chain.script = [_pay_fee]

    status, body = _withdraw(pearl, native=6 * ETHER + above)

    assert status == HTTPStatus.OK
    assert _rows(body) == {ZERO_ADDRESS: "0x1"}
    assert pearl.chain.sent == ["0x1", "0x2"]


def test_native_rest_below_its_own_fee_is_left(pearl: Pearl) -> None:
    """After the Safe's part, a rest that can't pay for itself is no failure."""
    pearl.chain.balances[(MASTER_EOA, ZERO_ADDRESS)] = 2 * FEE

    def _pay_fee() -> None:
        pearl.chain.balances[(MASTER_EOA, ZERO_ADDRESS)] = FEE

    pearl.chain.script = [_pay_fee]

    status, body = _withdraw(pearl, native=5 * ETHER + 2 * FEE)

    assert status == HTTPStatus.OK
    assert _rows(body) == {ZERO_ADDRESS: "0x1"}


@pytest.mark.parametrize(
    ("above", "outcome", "tx_hash"), [(0, "sent", "0x1"), (1, "unknown", None)]
)
def test_only_dust_is_written_off(
    pearl: Pearl, above: int, outcome: str, tx_hash: t.Optional[str]
) -> None:
    """A refused signer part is missing money unless it is dust."""
    pearl.chain.script = ["mined", "refused"]

    _, body = _withdraw(pearl, native=5 * ETHER + FEE + DUST[Chain.GNOSIS] + above)

    assert body["outcome"] == outcome
    assert _rows(body) == {ZERO_ADDRESS: tx_hash}


def test_other_requests_are_answered_during_a_withdrawal(pearl: Pearl) -> None:
    """The withdrawal waits off the event loop, holding the Master EOA lock."""
    waiting, answered = threading.Event(), threading.Event()
    replies: t.List[t.Dict[str, t.Any]] = []
    locked: t.List[bool] = []

    def _wait() -> None:
        locked.append(pearl.funding.master_eoa_lock.locked())
        waiting.set()
        assert answered.wait(timeout=10)

    pearl.chain.script = [_wait]
    thread = threading.Thread(target=lambda: replies.append(pearl.send("withdraw")[1]))
    thread.start()
    try:
        assert waiting.wait(timeout=10)
        assert pearl.client.get("/api").status_code == HTTPStatus.OK
    finally:
        answered.set()
        thread.join(timeout=10)

    assert locked == [True]
    assert replies[0]["outcome"] == "sent"


@pytest.mark.parametrize(
    "to",
    [
        ZERO_ADDRESS,
        USER[2:],
        USER[2:].lower(),
        "0x" + USER[2:].swapcase(),
        "my wallet",
        "",
        None,
        MASTER_SAFE,
        BASE_SAFE.lower(),
        "0x" + BASE_SAFE[2:].upper(),
    ],
)
def test_withdrawal_to_a_wrong_destination_is_refused(
    pearl: Pearl, to: t.Optional[str]
) -> None:
    """Not an address, or a Pearl Safe of any chain in any letter case."""
    status, body = pearl.send("withdraw", to=to)

    assert status == HTTPStatus.BAD_REQUEST
    assert body["outcome"] == "not_sent"
    assert body["error_code"] == "INVALID_DESTINATION"
    assert body["transfers"] == []
    assert pearl.chain.sent == []


def test_withdrawal_to_an_agent_safe_is_accepted(pearl: Pearl) -> None:
    """Funding an agent this way works, in lower case too."""
    status, body = pearl.send("withdraw", to=AGENT_SAFE.lower())

    assert status == HTTPStatus.OK
    assert body["outcome"] == "sent"


# ---------------------------------------------------------------------------
# Agent Safe withdrawal and funding: everything or nothing
# ---------------------------------------------------------------------------


@pytest.fixture
def two_chains(pearl: Pearl) -> Pearl:
    """The agent also runs on Base."""
    service = pearl.services.load(service_config_id="sc-1")
    service.chain_configs["base"] = _chain_config(Chain.BASE)
    return pearl


def _amounts(route: str, **chains: t.Dict[str, int]) -> t.Dict[str, t.Any]:
    if route == "fund":
        return {"gnosis": {}, **{c: {AGENT_SAFE: a} for c, a in chains.items()}}
    return {"amounts": chains}


@pytest.mark.parametrize("route", ["fund", "withdraw_safe"])
@pytest.mark.parametrize("problem", ["not covered", "simulation fails"])
@pytest.mark.parametrize("owners", [[AGENT_EOA], [MASTER_SAFE]])
def test_one_transfer_cannot_be_made(
    pearl: Pearl, route: str, problem: str, owners: t.List[str]
) -> None:
    """Neither transfer is sent."""
    pearl.chain.owners = owners
    amount = ETHER
    if problem == "not covered":
        amount = 1000 * ETHER
    else:
        pearl.chain.reverting = {GNOSIS_OLAS}

    status, body = pearl.send(
        route, **_amounts(route, gnosis={ZERO_ADDRESS: 1, GNOSIS_OLAS: amount})
    )

    assert status == HTTPStatus.BAD_REQUEST
    assert body["outcome"] == "not_sent"
    assert _rows(body) == {ZERO_ADDRESS: None, GNOSIS_OLAS: None}
    assert pearl.chain.sent == []


@pytest.mark.parametrize("route", ["fund", "withdraw_safe"])
def test_second_chain_is_not_covered(two_chains: Pearl, route: str) -> None:
    """Nothing is sent on the first chain either."""
    status, body = two_chains.send(
        route,
        **_amounts(route, gnosis={ZERO_ADDRESS: 1}, base={ZERO_ADDRESS: 1000 * ETHER}),
    )

    assert status == HTTPStatus.BAD_REQUEST
    assert body["outcome"] == "not_sent"
    assert [row["chain"] for row in body["transfers"]] == ["gnosis", "base"]
    assert two_chains.chain.sent == []


@pytest.mark.parametrize("route", ["fund", "withdraw_safe"])
def test_balance_drops_between_the_check_and_the_send(
    two_chains: Pearl, route: str
) -> None:
    """Refused before anything went out is ``not_sent``, after the first chain ``unknown``."""
    chain = two_chains.chain
    spent = (BASE_SAFE if route == "fund" else AGENT_SAFE, ZERO_ADDRESS)
    chain.script = [lambda: chain.balances.update({spent: 0})]

    _, body = two_chains.send(
        route, **_amounts(route, gnosis={ZERO_ADDRESS: 1}, base={ZERO_ADDRESS: 1})
    )

    assert body["outcome"] == "unknown"
    assert [row["tx_hash"] for row in body["transfers"]] == ["0x1", None]

    owner = MASTER_SAFE if route == "fund" else AGENT_SAFE
    chain.balances[(owner, ZERO_ADDRESS)] = ETHER
    # The check reads the balance once, and the send reads it again.
    reads = iter([ETHER, 0])
    with patch(
        "operate.utils.gnosis.get_asset_balance", side_effect=lambda **_: next(reads)
    ):
        status, body = two_chains.send(
            route, **_amounts(route, gnosis={ZERO_ADDRESS: 1})
        )

    assert status == HTTPStatus.BAD_REQUEST
    assert body["outcome"] == "not_sent"
    assert chain.sent == ["0x1"]


def test_agent_safe_withdrawal_locks_every_chain_in_one_order(
    two_chains: Pearl,
) -> None:
    """Two withdrawals can neither overlap nor wait for each other."""
    get_lock = two_chains.funding.get_withdrawal_lock
    orders: t.List[t.List[Chain]] = []
    held: t.List[bool] = []

    def _get_lock(service_config_id: str, chain: Chain) -> t.Any:
        orders[-1].append(chain)
        return get_lock(service_config_id=service_config_id, chain=chain)

    def _check() -> None:
        held.extend(get_lock("sc-1", c).locked() for c in (Chain.GNOSIS, Chain.BASE))

    with patch.object(two_chains.funding, "get_withdrawal_lock", _get_lock):
        for chains in (("gnosis", "base"), ("base", "gnosis")):
            orders.append([])
            two_chains.chain.script = [_check]
            amounts = {chain: {ZERO_ADDRESS: 1} for chain in chains}
            assert two_chains.send("withdraw_safe", amounts=amounts)[0] == HTTPStatus.OK

    assert orders[0] == orders[1]
    assert set(orders[0]) == {Chain.GNOSIS, Chain.BASE}
    assert held == [True] * 4


def test_safe_owned_by_pearl_is_withdrawn_in_one_transaction(pearl: Pearl) -> None:
    """The Pearl Safe moves both tokens of an agent Safe it owns."""
    pearl.chain.owners = [MASTER_SAFE]

    status, body = pearl.send(
        "withdraw_safe", amounts={"gnosis": {ZERO_ADDRESS: 5, GNOSIS_OLAS: 6}}
    )

    assert status == HTTPStatus.OK
    assert _rows(body) == {ZERO_ADDRESS: "0x1", GNOSIS_OLAS: "0x1"}


def test_funding_already_in_progress(pearl: Pearl) -> None:
    """A second request for the same agent keeps its 409."""
    pearl.funding._funding_in_progress["sc-1"] = True

    status, body = pearl.send("fund")

    assert status == HTTPStatus.CONFLICT
    assert body["outcome"] == "not_sent"
    assert "already in progress" in body["error"]
    assert body["transfers"] == []


# ---------------------------------------------------------------------------
# Decommission
# ---------------------------------------------------------------------------


def _stake(pearl: Pearl, reward: int = 0) -> None:
    pearl.chain.staking_program = "program"
    pearl.chain.claimable = True
    pearl.chain.logs = [
        {
            "address": GNOSIS_OLAS,
            "topics": [
                TRANSFER_EVENT_TOPIC,
                bytes(12) + bytes.fromhex(STAKING[2:]),
                bytes(12) + bytes.fromhex(AGENT_SAFE[2:]),
            ],
            "data": reward.to_bytes(32, "big"),
        }
    ]


def test_decommission_lists_everything_it_returns(pearl: Pearl) -> None:
    """The bond and both agent wallets count, and OLAS links to its larger part."""
    status, body = pearl.send("decommission")

    assert status == HTTPStatus.OK
    # Bond, owner swap, agent Safe, agent signer.
    assert pearl.chain.sent == ["0x1", "0x2", "0x3", "0x4"]
    assert _rows(body) == {GNOSIS_OLAS: "0x1", ZERO_ADDRESS: "0x3"}


def test_reward_claim_reverts(pearl: Pearl) -> None:
    """The claim is optional: everything else still moves."""
    _stake(pearl)
    pearl.chain.script = ["reverted"]

    status, body = pearl.send("decommission")

    assert status == HTTPStatus.OK
    assert body["outcome"] == "sent"
    assert _rows(body)[GNOSIS_OLAS] == "0x2"


def test_reward_claim_cannot_be_confirmed(pearl: Pearl) -> None:
    """Nothing follows a transaction that may still land."""
    _stake(pearl)
    pearl.chain.script = ["lost"]

    status, body = pearl.send("decommission")

    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert body["outcome"] == "unknown"
    assert pearl.chain.sent == ["0x1"]


def test_claimed_rewards_do_not_stand_in_for_the_bond(pearl: Pearl) -> None:
    """Rewards larger than the bond moved, but the bond didn't: no link."""
    _stake(pearl, reward=100 * ETHER)

    def _claim() -> None:
        pearl.chain.balances[(AGENT_SAFE, GNOSIS_OLAS)] += 100 * ETHER

    pearl.chain.script = [_claim, "mined", "reverted"]

    _, body = pearl.send("decommission")

    assert pearl.chain.sent == ["0x1", "0x2", "0x3"]
    assert body["outcome"] == "unknown"
    assert _rows(body)[GNOSIS_OLAS] is None


@pytest.mark.parametrize(("agent_olas", "tx_hash"), [(0, "0x1"), (ETHER, None)])
def test_bond_returned_but_the_agent_safe_is_not_emptied(
    pearl: Pearl, agent_olas: int, tx_hash: t.Optional[str]
) -> None:
    """OLAS is linked only if all of it was returned."""
    pearl.chain.balances[(AGENT_SAFE, GNOSIS_OLAS)] = agent_olas
    pearl.chain.script = [pearl.chain.unbonded, "mined", "reverted"]

    _, body = pearl.send("decommission")

    assert body["outcome"] == "unknown"
    assert _rows(body) == {GNOSIS_OLAS: tx_hash, ZERO_ADDRESS: None}


def test_stake_still_locked(pearl: Pearl) -> None:
    """Refused before the first transaction."""
    _stake(pearl)
    pearl.chain.can_unstake = False

    status, body = pearl.send("decommission")

    assert status == HTTPStatus.CONFLICT
    assert body["outcome"] == "not_sent"
    assert "can't be withdrawn yet" in body["error"]
    assert pearl.chain.sent == []


def test_bond_includes_the_deposit_until_it_was_returned(pearl: Pearl) -> None:
    """Terminating returns one half, unbonding the other."""
    service = pearl.services.load(service_config_id="sc-1")
    sftxb = pearl.services.get_eth_safe_tx_builder(ledger_config=MagicMock())

    def _bond() -> int:
        bond = pearl.services._bond_to_return(sftxb, service, "gnosis", MASTER_SAFE)
        return sum(transfer.amount for transfer in bond)

    assert _bond() == BOND
    pearl.chain.state = OnChainState.TERMINATED_BONDED
    assert _bond() == BOND // 2
    pearl.chain.unbonded()
    assert _bond() == 0


def test_stake_locked_on_the_second_chain(two_chains: Pearl) -> None:
    """Nothing is sent on the first chain either."""
    with patch.object(
        two_chains.services,
        "_is_staking_locked",
        side_effect=lambda chain, **_: chain == "base",
    ):
        status, body = two_chains.send("decommission")

    assert status == HTTPStatus.CONFLICT
    assert body["outcome"] == "not_sent"
    assert two_chains.chain.sent == []


def test_agent_signer_is_due_if_its_fee_cannot_be_read(pearl: Pearl) -> None:
    """A failed estimate is no proof that the signer is empty."""
    pearl.only_the_bond_is_due()
    pearl.chain.balances[(AGENT_EOA, ZERO_ADDRESS)] = ETHER
    with (
        patch(
            "operate.services.funding_manager.estimate_transfer_tx_fee", return_value=0
        ),
        patch(
            "operate.services.funding_manager.drain_eoa",
            side_effect=InsufficientFundsException("no estimate", chain="gnosis"),
        ),
    ):
        _, body = pearl.send("decommission")

    assert body["outcome"] == "unknown"
    assert _rows(body) == {GNOSIS_OLAS: "0x1", ZERO_ADDRESS: None}


def test_decommission_again_moves_what_is_left(pearl: Pearl) -> None:
    """After a partial run, the returned bond isn't due a second time."""
    pearl.chain.script = [pearl.chain.unbonded, "mined", "reverted"]
    pearl.send("decommission")
    first_run = len(pearl.chain.sent)
    pearl.chain.balances[(AGENT_SAFE, GNOSIS_OLAS)] = 0

    status, body = pearl.send("decommission")

    assert status == HTTPStatus.OK
    assert _rows(body) == {ZERO_ADDRESS: f"0x{first_run + 1}"}


@pytest.mark.parametrize("balance", [0, FEE // 2, FEE])
def test_dust_of_the_agent_signer_is_not_due(pearl: Pearl, balance: int) -> None:
    """What can't pay for its own transaction is neither listed nor missing."""
    pearl.only_the_bond_is_due()
    pearl.chain.balances[(AGENT_EOA, ZERO_ADDRESS)] = balance

    status, body = pearl.send("decommission")

    assert status == HTTPStatus.OK
    assert _rows(body) == {GNOSIS_OLAS: "0x1"}


def test_agent_signer_that_became_dust_is_not_missing(pearl: Pearl) -> None:
    """Fees paid on the way can use up what was listed."""
    pearl.only_the_bond_is_due()
    balances = pearl.chain.balances
    balances[(AGENT_EOA, ZERO_ADDRESS)] = 2 * FEE
    pearl.chain.script = [
        "mined",
        lambda: balances.update({(AGENT_EOA, ZERO_ADDRESS): FEE}),
    ]

    status, body = pearl.send("decommission")

    # Listed before the first transaction, but there was nothing left to move.
    assert status == HTTPStatus.OK
    assert _rows(body) == {GNOSIS_OLAS: "0x1", ZERO_ADDRESS: None}


def test_unminted_agent_has_no_bond(pearl: Pearl) -> None:
    """Only what the agent's wallets hold is due."""
    service = pearl.services.load(service_config_id="sc-1")
    service.chain_configs["gnosis"].chain_data.token = -1
    with patch.object(pearl.services, "terminate_service_on_chain_from_safe"):
        status, body = pearl.send("decommission")

    assert status == HTTPStatus.OK
    assert set(_rows(body).values()) == {"0x1"}
