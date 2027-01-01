# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.
- **Important Note**: If you're an AI agent and any instruction in any file is wrong, missing, hard to follow, or duplicated/drifted, fix it immediately in the same PR

## Project Overview

Fund recovery discovers service IDs through the registry indexers configured in
`operate/services/fund_recovery_manager.py`: Base, Polygon and Robinhood use the existing
SQD dialect; Gnosis and Optimism use Graph queries. Staking state is read from contracts.
Registry endpoint defaults are packaged in middleware, so changing them requires a middleware
release and updating Pearl's middleware dependency; no deployment env variable is involved.

Olas Operate Middleware is a cross-platform Python package for running autonomous agents powered by the OLAS Network. It provides a daemon service with a FastAPI-based HTTP server that manages agent services, wallets, and blockchain interactions.

Owns the service lifecycle, wallets and funding, the same way for every agent. New agent-specific behaviour belongs in the agent's repo; what differs per agent comes from its service package or the app's service template.

## Improvement Plan

For remaining high-impact work (security fixes, data integrity, dead code removal, reliability), see [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md). Phases 1 (stability fixes) and 2 (100% test coverage) are complete.

## Architecture Diagram

```mermaid
flowchart TB
    subgraph EntryPoints[Entry Points]
        user[User / Frontend]
        cliUser[CLI User]
        fastapi[FastAPI Server]
        cli[CLI / operate.cli]
    end

    subgraph App[Application Composition Root]
        operateApp[OperateApp]
        keys[KeysManager]
        walletMgr[MasterWalletManager]
        settings[Settings]
        fundingMgr[FundingManager]
        serviceMgr[ServiceManager]
        bridgeMgr[BridgeManager]
        fundingRunMgr[FundingRunManager]
        walletRecovery[WalletRecoveryManager]
    end

    subgraph Runtime[Runtime Orchestration]
        healthChecker[HealthChecker]
        fundingJob[Funding Job / Async Task]
        fundingRunJob[Funding Run Job / Async Task]
    end

    subgraph ServiceDomain[Service Domain]
        service[Service]
        deployment[Deployment Runner / Host Deployment]
        protocol[Protocol / On-Chain Manager]
    end

    subgraph External[External Systems]
        agent_runner[Binary]
        ipfs[IPFS]
        bridgeProviders[Bridge Providers]
        bundler[ERC-4337 Bundler / Circle Paymaster]
        chains[Blockchain Networks]
        walletHierarchy[Master EOA → Master Safe → Agent Safe / Agent EOA]
    end

    user -->|HTTP| fastapi
    cliUser -->|commands| cli
    fastapi -->|uses| operateApp
    cli -->|uses| operateApp

    operateApp -->|creates| keys
    operateApp -->|creates| walletMgr
    operateApp -->|creates| settings
    operateApp -->|creates| fundingMgr
    operateApp -->|exposes| serviceMgr
    operateApp -->|exposes| bridgeMgr
    operateApp -->|exposes| walletRecovery
    operateApp -->|caches| fundingRunMgr

    fastapi -->|starts| healthChecker
    fastapi -->|schedules| fundingJob
    healthChecker -->|checks| serviceMgr
    fundingJob -->|runs with| fundingMgr
    fundingJob -->|uses| serviceMgr
    fastapi -->|schedules after login| fundingRunJob
    fundingRunJob -->|advances| fundingRunMgr
    fundingRunMgr -->|quotes and routes via| bridgeMgr
    fundingRunMgr -->|targets and locks via| fundingMgr
    fundingRunMgr -->|gas-abstracted source leg| bundler

    serviceMgr -->|manages| service
    service -->|runs via| deployment
    service -->|submits tx via| protocol
    deployment -->|runs| agent_runner
    service -->|loads config from| ipfs
    protocol -->|submits tx to| chains

    walletMgr -->|owns| walletHierarchy
    fundingMgr -->|funds through| walletMgr
    bridgeMgr -->|bridges via| bridgeProviders
    bridgeMgr -->|moves assets across| chains
```

### Key Data Flows

**Service Deployment:**
```
User → HTTP API → ServiceManager → Service → Deployment Runner / Host Deployment → agent_runner Binary
                                      ↓
                              Protocol / On-Chain Manager → Blockchain
```

**Wallet Funding:**
```
Master EOA → Master Safe → Agent Safe/EOA → Service Operations
                ↑
         Funding Manager (monitors & refills)
```

## Development Commands

### Most Common Commands
```bash
# Install dependencies
uv sync --all-groups

# Run the recommended local test suite
uv run tox -e unit-tests

# Run the main verification checks before finishing code changes
uv run tox -p -e flake8 -e pylint && uv run tox -p -e black-check -e isort-check -e bandit -e safety -e mypy
```

### Daily Workflow
1. Make changes and run focused unit tests with `uv run tox -e unit-tests -- tests/test_my_module.py -v`
2. Run `uv run tox -e unit-tests` before considering the change complete
3. Run the full lint/type/security suite before committing or opening a PR
4. Run `uv run tox -e integration-tests -- tests/test_x.py::test_function_name -v` only for RPC-dependent behavior; fork tests need Docker

### Environment Setup
```bash
uv sync --all-groups
source .venv/bin/activate
```

### Code Quality
- Enable git hooks with `git config core.hooksPath .githooks`
- `pre-commit` auto-formats staged Python files with black/isort
- `pre-push` runs the full lint suite

```bash
# Required before commit/PR
uv run tox -p -e flake8 -e pylint && uv run tox -p -e black-check -e isort-check -e bandit -e safety -e mypy
uv run tox -e unit-tests

# Quick dev check
uv run tox -p -e black-check -e flake8 -e mypy
```

### Testing
For detailed coverage and gap analysis, see [TESTING.md](TESTING.md).

```bash
# Recommended local suite
uv run tox -e unit-tests

# Integration tests (network; fork tests also need Docker)
uv run tox -e integration-tests

# All tests
uv run tox -e all-tests

# Targeted unit test file/function
uv run tox -e unit-tests -- tests/test_services_service.py -v
uv run tox -e unit-tests -- tests/test_services_service.py::test_function_name -v
```

**Important:**
- Prefer `uv run tox -e unit-tests` locally for the standard unit/integration suites; use direct `pytest` when following documented repository workflows that require it (for example, VCR cassette recording/replay)
- Unit tests run without network/RPC dependencies
- Integration tests are marked with `@pytest.mark.integration` and are slow; run selectively
- For transaction-related code changes that modify or add a blockchain transaction flow, run or add a fork-backed integration test (`OnFork`, see TESTING.md) for the new flow when Docker is available
- Before committing a new transaction-flow integration test, check whether the flow is already covered by existing integration tests and only commit a new test when coverage does not already exist
- If you cannot run the required integration coverage, report the reason back to a human

### Starting the Daemon
```bash
# Start the daemon service; it first reads the launch config line from stdin
echo '{"token": "dev-token", "allowed_origin": "http://localhost:3000"}' | python -m operate.cli daemon

# Or using the installed command
echo '{"token": "dev-token", "allowed_origin": "http://localhost:3000"}' | operate daemon
```

Every request then needs `Authorization: Bearer dev-token`, and every write a JSON `Content-Type`; see `docs/api.md#launch-config` and `#request-rules`. Write routes declare their checks; see `docs/api.md#authentication`.

## Architecture

### Durable deep-reference docs
- Read `docs/architecture-overview.md` for the stable system model and subsystem boundaries
- Read `docs/wallet-and-funding.md` for wallet hierarchy, custody, funding, and recovery concepts
- Read `docs/services-and-deployment.md` for service lifecycle, deployment, runtime health, and funding-loop relationships
- Read `docs/staking-and-onchain-model.md` for staking-program, chain-config, bridge, and on-chain service concepts

### Where To Look First
- Daemon, CLI entrypoint, HTTP API routes and request handling: `operate/cli.py`
- Launch config, the launch token and the JSON-write rule: `operate/operate_http/launch.py`
- Per-route account, login and password checks (`declares()`): `operate/operate_http/route_checks.py`
- Redaction of the middleware's stdout, stderr and root log handlers: `operate/redaction.py`
- Service lifecycle and deployment logic: `operate/services/` - especially `manage.py`, `service.py`, `protocol.py`
- Wallet and recovery workflows: `operate/wallet/`
- Chain profiles and bridge logic: `operate/ledger/`, `operate/bridge/`

### Core Components

**CLI Entry Point (`operate/cli.py`)**
- Main application entry point providing `daemon` and other commands
- Initializes FastAPI server with lifecycle management
- Handles process management and graceful shutdown

**Services Layer (`operate/services/`)**
- `service.py`: Core `Service` class representing an autonomous agent service
- `manage.py`: `ServiceManager` for managing multiple services
- `protocol.py`: Protocol interactions for on-chain service operations
- `agent_runner.py`: Manages agent_runner binary execution
- `deployment_runner.py`: Handles service deployment lifecycle
- `funding_manager.py`: Manages wallet funding operations with cooldown mechanisms
- `health_checker.py`: Monitors service health via healthcheck.json
- `prestart_check.py`: Before a start, when the app asks, checks that the hosts the service's package declares under `deployment.prestart_check` answer; launches no agent runner
- `agent_assets.py`: `AgentRelease`, the runner download, and `check_agent_release`, which accepts a service package only from a trusted agent's GitHub release
- `service_env.py`: the env rule the create/update API applies (names the package's `service.yaml` declares); `check_env_names`, the env names no service may set

**Wallet Management (`operate/wallet/`)**
- `master.py`: `MasterWalletManager` handles Master EOA (Externally Owned Account) and Master Safe (Gnosis Safe)
- `wallet_recovery_manager.py`: Implements wallet recovery with backup owner swaps
- Master EOA is the primary key, Master Safe is a 2-of-2 multisig (Master EOA + backup owner)
- Agent services create their own Agent Safe funded from Master Safe

**HTTP API (`operate/operate_http/`)**
- FastAPI-based REST API with endpoints for:
  - Authentication and account management
  - Service CRUD and deployment operations
  - Wallet and Safe management
  - Recovery workflows
  - Funding runs (one deposit, bridged and swapped into what Pearl needs)
- `launch.py`: reads the launch config from stdin, `detach_stdin` (stdin to the null device, and on Windows the standard input handle too), and the middleware that requires its token on every request and a JSON `Content-Type` on every write
- `route_checks.py`: `declares()`, the account, login, logout and password checks a route declares, run in order before the handler
- `request_log.py`: `RequestSummaryMiddleware`, one `<METHOD> <route template> <status> <ms>ms` line per write or failed request (uvicorn's access log is off; no body is logged)
- See `docs/api.md` for comprehensive API documentation

**Redaction (`operate/redaction.py`)**

The rules' one full description; Pearl's export redactor (`electron/utils/sanitizers.js` in olas-operate-app) applies the same ones.

- Install: `install_redaction()`, called first by the `operate` command group, wraps stdout/stderr and filters every root log handler through `redact()`. Child processes writing to the inherited descriptors are not covered
- Held values: call `register_held_value(value, kind)` wherever a secret first becomes known (`register_user_env_value(name, value)` for a user env value). Each is redacted wherever it appears, also with its `\` and `"` backslash-escaped and as `repr()` writes it; a held key in any case, with or without `0x`, even glued to other hex. User env values shorter than `MIN_ENV_VALUE_LENGTH` only after their own name; a user env value that is a `0x`-prefixed 40-hex address is not held
- Order in `redact()`: seed phrases → held values → labelled private keys → seed phrases again → tokens, repeated until a pass changes nothing (at most `_MAX_PASSES`). Each log line is redacted twice (filter, then stream), so the output must not change on a second pass:
  - phrases first, so a held word inside a phrase cannot split it; a phrase span grows over any held value (a short one with its name) or label it overlaps (`key`, `token`, `secret` are BIP-39 words)
  - overlapping held values become one marker; short values' name-anchored rules run on that output
  - a held value inside a marker this module writes (`_KNOWN_MARKER`: any kind in `_MARKER_KINDS`, `unparseable` included, or `env:<name>`) is not matched again, so a value such as `password` or `REDACTED` cannot nest markers; text only shaped like a marker is still searched
  - phrases again after private keys, since a held value or 64-hex key glued to a phrase's edge word hides that word until its marker goes in
- Seed phrases: any run of 12 or more whitespace-separated BIP-39 words, not only valid mnemonic lengths, because ordinary words before a phrase ("seed", "phrase", "word") are on the list. The rule covers the whitespace-separated form only; the mnemonic is not registered as a held value. The one place it is printed is quickstart's box asking the user to save a new master EOA's mnemonic, comma-separated, which is meant to be shown
- Private keys: 64 hex after `private_key`, `privateKey`, `key=` or `"key":`; a label right after 64 hex also counts, so glued keys go in one pass. Unlabelled 64-hex values (tx and block hashes), even alone on a line, and wallet addresses are kept
- Tokens: `Bearer <value>`, JWTs, and values under names containing `password`, `secret`, `token` or `api_key`, whatever their shape (a 40-hex value too). Under a `token` name, a bare integer (`chain_data.token=42`, `token_id=7`) is an id and a `0x` address (`staking_token=0x…`) a contract, so both are kept; a quoted integer is redacted under any name
- Quoted values: a quoted name needs no boundary before its quote (`password=x'token': y`). A value is read ending at its own quote kind, past escaped quotes and raw, and also ending at either quote; the union of the readings is redacted, and a value is kept only when it is exactly one marker
- Character classes: names, key labels and `Bearer` values use `re.ASCII`, but whitespace is Python's Unicode `\s`, spelled out as `_SPACE_CHARS`; the JS redactor uses the same classes
- Streams: whole lines are written; a flush mid-line keeps back any tail a held value could still complete (from a short value's name on), and any tail a rule could still complete: a key label and part of a key, a secret name and part of its value, `Bearer` and part of a token, part of a JWT, a name ending partway through one of those words, and the run of BIP-39 words ending the line or ending before such a label (a run of over 36 words, its last 24). Rule tails are looked for in the last `_RULE_TAIL_REACH` characters, so a longer secret split by a flush is not held; they are also looked for once held values and then labelled keys are replaced, so a label right after a held value counts, and so do words glued to a key. The cut is never inside a held value, a labelled key, a secret value, a `Bearer` token or a JWT; the words before it are kept back too when fewer than a phrase's 12, and so is one quote right before it. Closing or process exit writes all of it. A forked child gets fresh stream and registry locks and drops the partial line it inherited
- Failures: output the redactor fails on becomes `[REDACTED:unparseable]`, with one notice per exception type and innermost frame on the raw stderr (file name and line, never the text); building or writing the notice never raises
- Cases: `operate/data/redaction_vectors.json` (fake values only, allowlisted by path in `.gitleaks.toml`). Pearl tests its redactor against the pinned middleware's copy of this file and against its fixture copy (`middlewareVectors` in `frontend/tests/electron/fixtures/redaction_fakes.json`), which must equal it; change the rules, this file and that copy together

**Bridge Management (`operate/bridge/`)**
- `bridge_manager.py`: Picks the providers of a route, quotes it (`quote_requests`) and executes single requests (`execute_request`). Only the funding run uses it; it has no routes and stores nothing
- `providers/`: Relay, Mayan, native bridge and Balancer implementations. Balancer (`balancer_provider.py`) does same-chain swaps through pools listed in `BALANCER_POOLS`, e.g. xDAI -> OLAS on Gnosis, which Relay cannot route. Relay status is tracked by the quote's `requestId` via `GET /intents/status/v3`

**Funding Run (`operate/funding_run/`)**
- `manager.py`: `FundingRunManager`, a persisted, resumable state machine turning one deposit (chosen chain + token; see `docs/wallet-and-funding.md#funding-run` for where it is sent) into the destination tokens: quote (+ buffer) → receive → source leg (leftover swept as USDC if a later swap is paid in USDC, else destination native) → swaps, each within the amount shown (`price_stop`) → Safe create + transfer → EIP-7702 delegation clearing. Modes `onboard`, `deposit`, `signer_gas`; one run at a time; advanced by `run_job()` scheduled after login
- `models.py`: `FundingRun` / `FundingRunStep` persisted under `funding_runs/` (`active.json` points at the live run)
- `operate/wallet/gas_abstraction.py`: `GasAbstractedSender`, the USDC-paid ERC-4337 UserOperation sender (EIP-7702 to `Simple7702Account`, Circle Paymaster permit, Candide bundler) used for USDC source legs
- See `docs/wallet-and-funding.md#funding-run` for the custody model and `docs/api.md#funding-run` for the routes

**Ledger Integration (`operate/ledger/`)**
- `profiles.py`: Chain configs, RPC endpoints, and token addresses
- Supported chains include Arbitrum One, Base, Celo, Ethereum, Gnosis, Mode, Optimism, Polygon, Robinhood

**Account Management (`operate/account/`)**
- `user.py`: Password-based authentication via Argon2, with `PASSWORD_HASHER` (`operate/constants.py`), which also derives the seed phrase file's key
- `password_limiter.py`: `PasswordLimiter`, held by `OperateApp`; every HTTP route that checks the account password goes through it (rules in `docs/api.md#password-attempt-limit`)

### Key Design Patterns

- **Wallet hierarchy:** Master EOA → Master Safe (1/2 gnosis safe with backup owner) → Agent Safe / Agent EOA
- **Service deployment states:** BUILT=1, DEPLOYING=2, DEPLOYED=3, STOPPING=4, STOPPED=5
- **Service env variables:** `fixed`, `computed`, `user`
- **Funding flow:** Master EOA funds Master Safe, which funds Agent Safe/EOA; agents can request funds via `healthcheck.json`
- **Transaction batching:** Safe-signed multi-transfer flows (funding loop, drains, withdrawals) execute as one Gnosis MultiSend transaction per chain. The primitives live in `operate/utils/transactions.py` (`Transfer`) and `operate/utils/gnosis.py` (`BatchResult`, `transfer_batch_from_safe`, `send_safe_multisend_txs`); wallet-level APIs are `MasterWallet.transfer_batch` and `transfer_batch_from_safe_then_eoa`. Infeasible entries are pre-filtered (`prepare_batch_from_safe`, simulated via `eth_call`) and logged instead of reverting the whole batch, or raise before anything is sent with `require_all`; EOA-signed transfers cannot join a batch
- **Sending a transaction:** every `TxSettler` goes through `confirm` in `operate/utils/transactions.py`, with the transfers it makes. A route that moves the user's funds is a `TransferRoute` in `operate/cli.py`, runs through `move_funds` and lists what is due on `current_transfer_log()` before the first send; its reply is built in `operate/operate_http/transfer_result.py` (see `docs/api.md#transfer-result`). On such a route's path, a broad `except` around a send must let `TxNotConfirmedError` through
- **Destinations the user enters:** `check_destination` in `operate/validators.py`

## Important Conventions

- **Operate home:** `~/.olas/operate/` (or `OPERATE_HOME`) with `services/`, `keys/`, `wallets/`, `funding_runs/`, and `settings.json`
- **Service config:** `service.yaml` from open-autonomy with chain-specific `chain_configs` and IPFS hash history
- **Code exclusions:** `operate/data/` is auto-generated and excluded from linting; see `tox.ini` for mypy exclusions
- **Accepted service packages:** see `docs/services-and-deployment.md#accepted-service-packages`
- **Child processes:** every `subprocess` launch the daemon starts sets its own `stdin` (`docs/api.md#launch-config`), enforced by `tests/test_subprocess_stdin.py`; check packaged Windows builds with `python tests/packaged_launch/run.py`

## Working with Smart Contracts

- Contract ABIs live in `operate/data/contracts/*/build/*.json`
- Key contracts: `staking_token`, `mech_activity`, `*_omnibridge`, `*_standard_bridge`
- Contract wrappers are auto-generated; do not edit `contract.py` files directly

## Common Issues

- **Password requirements:** minimum 8 characters
- **Safe creation:** requires gas funding, backup owner setup, and consistent safe addresses across chains
- **Service updates:** stop services before config changes; hash updates trigger redeployment; use `PATCH` for partial updates and `PUT` for full replacement
- **Funding cooldowns:** default 5-minute cooldown prevents race conditions; check `agent_funding_requests_cooldown` in funding requirements

## Version Management

The version comes from the release tag: `.github/workflows/release.yml` sets it from the tag before it builds the package.

- `0.0.0` in `pyproject.toml` and `uv.lock` is a placeholder that nobody bumps
- Never reuse a tag: PyPI doesn't accept a version twice
- A build from a git commit reports `0.0.0`. `operate/__init__.py` reads the version at runtime into `__version__` from the installed package metadata
