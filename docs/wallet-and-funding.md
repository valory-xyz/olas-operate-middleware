# Wallet and Funding Model

## Purpose

This document explains the durable wallet hierarchy, custody model, funding flows, and recovery concepts used by Olas Operate Middleware.

## Core idea

The middleware separates custody across multiple layers so that service operation, funding, recovery, and on-chain ownership can be coordinated without collapsing everything into a single key or balance pool.

The stable mental model is:

`User-controlled root wallet → managed operational safes → agent EOA → service safe → service operations`

## Wallet hierarchy

### User-controlled root wallet (Master EOA)
The root wallet is the user-controlled source of ownership and authority.

Its stable role is to:
- anchor wallet ownership,
- provide the trust root for controlled assets,
- bootstrap and restore the rest of the custody model,
- serve as the origin of user-authorized operational funding.

### Managed operational safes (Master safes)
The next layer provides managed operational custody.

In the current implementation, the master safe is configured with threshold `1`, so the durable model here is a 1-of-2 safe with a backup-owner-aware ownership arrangement multisig.

Its stable role is to:
- hold funds intended for service operation,
- create separation between user-rooted ownership and day-to-day service funding,
- provide a safer coordination point for moving assets toward service-level custody,
- support backup/recovery-aware ownership arrangements.

A new master safe only gets the linked backup owner (`canonical_backup_owner`),
or with none linked one already on an existing master safe; the full rule is in
[`POST /api/wallet/safe`](api.md#post-apiwalletsafe). It applies to that route
and the funding run; Quickstart calls `create_safe` directly and is not checked.

### Service-level custody
Each service operates with its own custody boundary.

At a durable level, this service-side custody includes:
- a **service safe** as the service-level custody boundary,
- an **agent EOA** as the service-side operating identity.

Their stable roles are:
- isolate service funds from the global custody layer,
- hold assets required for service runtime and on-chain actions,
- separate per-service operational risk from root-level ownership,
- allow service operation to proceed without collapsing all control back into the root wallet.

## Service-safe ownership transitions

The service safe is not a permanently fixed owner-controlled object.
Its control relationship changes with the service’s on-chain lifecycle.

The durable pattern is:
- the **agent EOA** acts as the service-side operating identity during the phases where the service is actively operating as an OLAS service,
- the **master safe** acts as the root-side recovery and control anchor,
- ownership/control of the **service safe** can be swapped between the agent EOA and the master safe depending on the service’s on-chain state.

This matters architecturally because the wallet model is designed to balance two needs that would otherwise conflict:
- giving the service enough direct control to operate,
- preserving higher-level control and recoverability when the protocol lifecycle requires it.

## New Safes

The address of a new Safe is worked out locally (`operate/utils/safe_address.py`) before it is created. Its number comes from the owner's address and an index that starts at 0; for a service safe, the chain and the service ID are included too.

- **Master safe:** a retry looks at the expected address first and uses the Safe there, so it creates no second one. A saved `safe_nonce` is still used, which keeps one address on every chain. The Safe is saved, given its backup owner and funded only after its owners were read: the Master EOA alone, or on a retry also with the backup owner. A saved Safe that still lacks its backup owner gets it before it is funded.
- **Service safe:** if the address is taken, the next index is used, for at most `MAX_WALLET_INDEXES` indexes. The service registry must report the expected address, or the saved one when the Safe is reused, and the agent EOA must be its only owner once the service is deployed; a retry checks that again. Another address stops the deploy.
- A service safe that the registry reports but that isn't saved is accepted if its only owner is the agent EOA or the master safe, and it is at one of those addresses or its creation transaction leads to its address with the agent EOA as the owner (`operate/services/agent_wallet.py`). It is then saved and, at the end of the deploy, topped up to the initial funding. What is still due of the initial funding is saved per address and asset until it was sent or the funds are withdrawn. One `POST /api/v2/service/{service_config_id}/fund` payment that covers all of an amount settles it too. A retry sends only what the balance still lacks of it. What is due to an agent key that was replaced in the meantime is dropped with a warning in the log.

An unexpected owner of an existing master safe is logged when the owners are read; with no linked backup owner, a single other owner is taken to be it. The log entry itself blocks nothing.

## Why the hierarchy exists

The hierarchy separates four concerns that should not be conflated:
- ownership,
- operational funding,
- service execution,
- recovery.

That separation allows services to be funded, operated, and recovered without giving every service direct control over the root custody layer, while still allowing service-safe control to shift between service-side and root-side custody as the on-chain lifecycle changes.

## Chain-aware custody

The custody model is chain-aware rather than single-chain.

This means:
- service and operational custody can exist on multiple chains,
- chain-specific safe addresses and balances matter,
- funding and recovery logic must account for the chain on which a service is operating.

## Funding model

### Funding direction
The durable funding direction is:

1. the user-controlled root wallet is funded,
2. managed operational custody holds service-operational funds,
3. service-level custody receives the funds it needs,
4. running services use those funds for ongoing service and on-chain obligations.

### Why funding is coordinated centrally
Funding is not left entirely to each service because the middleware needs one coordinating layer for:
- determining what each service requires,
- moving funds safely across custody boundaries,
- avoiding duplicate or conflicting funding actions,
- handling periodic refill and claim behavior over time.

### Batched execution
When a single operation moves several assets or funds several addresses
from Safe custody (the periodic funding pass, a drain, a withdrawal),
those transfers execute together as one batched on-chain transaction per
chain (a Gnosis Safe MultiSend) rather than as a sequence of individual
transactions. This keeps gas overhead and settlement latency down and
narrows the window in which an operation can be left half-done.

Two durable properties follow from this model:

- Entries that cannot succeed (insufficient balance for the requested
  amount, a transfer that would revert) are filtered out and logged
  before the batch is sent, so one infeasible asset does not block the
  rest of the operation. Flows that promise exact amounts (such as
  partial withdrawals) instead fail loudly when any requested transfer
  cannot be included. If the RPC can't check a transfer, nothing in the
  batch is sent and the operation fails.
- Only Safe-signed transfers can join a batch. Transfers signed by an
  EOA (the root wallet, or an agent key acting alone) always settle as
  individual transactions, so mixed operations consist of one batched
  Safe transaction plus individual EOA transactions for any remainder.

## Funding run

A funding run lets the user fund Pearl with **one** transfer of a token they
already hold, on a chain they choose, instead of sending the exact token to
the exact address on the exact chain twice (Master EOA and Master Safe).
It lives in `operate/funding_run/` and is exposed under `/api/funding_run`
(see [api.md](api.md#funding-run)).

### Modes
The three modes differ only in how the target is produced and where funds
end up; quoting, monitoring and execution are shared:

- `onboard`: the service's net shortfall on its home chain, from
  `FundingManager.destination_targets`. That shortfall already includes the
  Master EOA reserve (and, before the Safe exists, the larger
  `DEFAULT_EOA_TOPUPS_WITHOUT_SAFE` that pays for creating it), so the quote
  adds only transfer gas. Ends in the Master Safe.
- `deposit`: user-entered **amounts to add** to the Pearl Wallet. Funds it
  already holds are never netted or counted as received. Ends in the Master
  Safe.
- `signer_gas`: the Master EOA native reserve (`DEFAULT_EOA_TOPUPS`). Ends in
  the Master EOA, and a Safe is never created. On a cross-chain run, anything
  above the reserve moves to the Master Safe when one exists on that chain; a
  same-chain run funded in native is exact (below) and leaves an overpayment
  on the Master EOA.

### Flow
1. **Quote**, walking backwards from the net targets: destination swaps from
   a carrier token (USDC when the source is USDC, otherwise native; native
   for targets only a native Balancer pool holds, such as OLAS on Gnosis), then a
   source leg that delivers the carrier plus destination native for every
   later step, so only the source leg ever needs gas abstraction. The amount
   asked adds a buffer per step kind present (`FUNDING_RUN_BUFFER_BPS`), so
   price movement before the final re-quote does not ask the user for more.
   An **exact run** (a single net target funded with that token on its own
   chain; for `onboard`/`deposit`, only a non-native target, which never
   includes the Master EOA reserve, with the Master Safe present) skips
   all of this: the user sends exactly the target, and RECEIVE is its only
   step. It goes straight to the Master Safe, except on a `signer_gas` run,
   which deposits to the Master EOA.
2. **Receive**: the user sends the quoted amount to the Master EOA on the
   source chain, in one transfer or several. "Received" is derived from the
   current Master EOA balance (the Master Safe balance on an exact
   `onboard`/`deposit` run), so partial deposits and restarts need no
   bookkeeping. On a same-chain run the targets were already netted against
   that balance, so part of the balance at run creation does not count:
   - exact `onboard`/`deposit`: the whole Master Safe balance.
   - `onboard`: what the netting used (`eoa_used` from
     `FundingManager.destination_targets`); for a native source, at least
     the Master EOA reserve it holds.
   - `deposit`: the whole Master EOA balance.
   - `signer_gas`: the whole native Master EOA balance.

   The rest of the source-token balance held before the run counts toward
   the quote but is not a deposit (`prior_received`). Once a deposit arrives,
   a waiting run can no longer be cancelled or replaced. Once the deposit
   covers the quote without its buffer, the run re-quotes once more. It freezes
   and starts if the deposit covers that new quote without its buffer, and the
   new quote without its buffer is at most the amount last shown. Otherwise it
   shows the new quote and keeps waiting.
3. **Source leg**, **swaps** and **Safe create + transfer** (everything above
   the Master EOA reserve moves to the Master Safe), then, for USDC sources,
   **delegation clearing**. Before the source leg is sent, the request that
   delivers destination native is re-quoted as exact-input (Relay
   `EXACT_INPUT`) over its input plus the leftover, which then leaves the
   origin Master EOA with the run and arrives as destination native. The
   leftover is what was received above the larger of the raw quote and what
   the run needs now: its current source requests and, on a same-chain run,
   the tokens it keeps for its targets and swaps, with the swap buffer. The
   exact-input quote is used only if it still delivers what the quoted leg
   promised. Funds held before the run only pay toward the raw quote and are
   never swept. What stays behind is the unused part of the USDC gas allowance
   (for a native source twice its gas, in case gas costs more at send time)
   and, on a same-chain run, of the swap buffer. A retry re-sweeps against the
   current balance.

   The run stores the backup owner its Master Safe will get, and the Safe step
   checks it again before creating the Safe (see
   [`POST /api/funding_run`](api.md#post-apifunding_run)).

Each bridge provider checks its quote against the request when the quote arrives
and again before anything is signed (`Provider._check_reply`, extended by the providers that use an outside reply). A quote refused on
arrival counts as a failed quote, so the next provider is tried; one refused
later fails the step with nothing sent. The reason is in the logs. The input of
every later quote that the user isn't shown first stays within the request's
`max_from_amount`. A new quote from `POST /api/bridge/bridge_refill_requirements`
is shown, so it may exceed the limit and then raises it. The limit works like this:

- For a bundle, it is the highest quoted input the user was shown. For a run, it
  is the input in the last quote before the run starts; its swaps, which are
  quoted again after the source leg, also get the deposited swap buffer.
- A source leg that also sweeps the leftover may take the leftover on top; a
  retry without the sweep goes back to the amount before it.
- A run saved by an older version may not know the amount shown for a request.
  Such a request isn't quoted again, so its step fails or stays failed; the run
  can then be cancelled.

A Relay bridge is paid at Relay's deposit contract; only `RELAY_SWAP_FIRST_TOKENS`
may be bridged through a swap contract instead. A Relay swap on one chain pays a
swap contract, whatever the token, and its approval is Pearl's own if the reply
has none.

Routing reuses the bridge providers through `BridgeManager.quote_requests`,
which never touches the Transak/bridge flow's cached bundle. One run exists at
a time. The run is persisted in `funding_runs/<id>.json` (with
`funding_runs/active.json` pointing at the live one and indexing each
service's latest completed `onboard` run), and every transition is
stored before its side effect: after a restart a step with a recorded UserOp
hash, tx hash or Relay `requestId` is reconciled, never blindly resent, and a
retry re-quotes only failed requests. A `FAILED` run with nothing in flight
can be cancelled instead, leaving its funds in the Master EOA. While a run moves Master EOA funds it
holds `FundingManager.master_eoa_lock`, so the periodic funding job cannot
spend them mid-run.

### Gas abstraction and custody
A USDC source on a chain with a Circle Paymaster (`CIRCLE_PAYMASTER`:
Ethereum, Base, Optimism, Polygon, Arbitrum) works from a zero native balance.
The source leg is one ERC-4337 UserOperation (`GasAbstractedSender`):

- the Master EOA signs an **EIP-7702 authorization** delegating its own
  address to `Simple7702Account`, bound to the source chain id (never 0,
  which would be valid on every chain);
- an **EIP-2612 permit** lets the Circle Paymaster take at most the run's
  `usdc_gas_cap` of USDC for gas; unused allowance is not spent. The cap is
  sized at quote time (`GasAbstractedSender.usdc_gas_cap`): the gas the
  bundler's estimation makes the paymaster pre-charge for, at the live max fee
  and the USDC price of source-chain native taken from the leg's own quote,
  plus a margin, and never below `GAS_ABSTRACTION_USDC_CAP[chain]`. It is
  part of the quoted deposit;
- the UserOperation is signed over a hash worked out locally, which must equal
  the EntryPoint's, and submitted to Candide's public bundler.

All three signatures come from the Master EOA key inside the wallet class,
with no user prompt. Custody properties:

- Master Safe ownership and backup-wallet recovery are unaffected: Safe
  checks owner signatures with `ecrecover`, independent of code at the owner
  address.
- The recovery phrase path is unaffected: the key is unchanged and can always
  re-delegate or clear the delegation.
- The delegation lasts only for the run. It would persist on-chain until
  replaced, so the run ends with a self-sponsored type-4 transaction
  delegating to `address(0)`, paid with source-chain native the source leg
  reserves for it (`CLEAR_DELEGATION_GAS_RESERVE`), with the gas margin and
  short retry budget of `CLEAR_DELEGATION_*` in `operate/constants.py`.
  Clearing never fails the run; a transaction not mined within that budget
  is confirmed on a later tick, and a failed one is retried in the
  background and at start-up until the Master EOA has no code. While live, `Simple7702Account`
  accepts calls only from itself
  or the EntryPoint, and only with the Master EOA's own signature.

Chains without a Circle Paymaster (Gnosis, Robinhood) accept native sources
only, which pay their own gas.

## Health and funding relationship

Funding is related to service health, but it is not identical to it.

The durable relationship is:
- service runtime produces signals about readiness and need,
- those signals are persisted in local state,
- funding logic uses that information to maintain operability,
- health observation and funding maintenance remain separate but coordinated concerns.

## Recovery model

Recovery is part of the intended wallet architecture, not an afterthought.

The stable recovery concept is:
- custody is designed with restoration in mind,
- backup ownership and wallet restoration protect long-term operability,
- recovery acts on top of the wallet hierarchy rather than bypassing it,
- service operability depends on the recovery path remaining viable.

## Stable invariants

The following are intended architectural invariants:

- The root wallet is the ownership anchor, not the everyday service runtime wallet.
- Service-level custody is isolated from root-level custody.
- Funding decisions are coordinated centrally rather than ad hoc inside each service.
- Recovery is a designed part of the custody model.
- The wallet model is chain-aware and must be understood together with service and on-chain context.

## What is intentionally not in scope here

This document does not try to describe:
- exact transfer helper behavior,
- per-chain operational edge cases,
- RPC and gas-management details,
- API payloads for wallet actions.

Those are more volatile than the wallet and funding model itself.
