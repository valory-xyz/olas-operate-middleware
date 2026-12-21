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
- `prestart_check.py`: Runs the agent runner's own `prestart-check` command before a start, when the app asks
- `service_allowlist.py`: `ServiceAllowlist`, the packages, agent releases and env variables the create/update API accept; `check_env_names`, the env names no service may set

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
  - Bridge operations for cross-chain transfers
- `launch.py`: reads the launch config from stdin, and the middleware that requires its token on every request and a JSON `Content-Type` on every write
- `route_checks.py`: `declares()`, the account, login, logout and password checks a route declares, run in order before the handler
- `request_log.py`: `RequestSummaryMiddleware`, one `<METHOD> <route template> <status> <ms>ms` line per write or failed request (uvicorn's access log is off; no body is logged)
- See `docs/api.md` for comprehensive API documentation

**Redaction (`operate/redaction.py`)**
- `install_redaction()`, called first by the `operate` command group (so before every command and its first log line), wraps stdout/stderr and filters every root log handler through `redact()`; child processes writing to the inherited descriptors are not covered
- The stdout/stderr wrapper writes whole lines; a flush mid-line keeps back any tail a held value could still complete (from a short value's name on), and closing or process exit writes all of it. A forked child gets fresh stream and registry locks and drops the partial line it inherited
- `register_held_value(value, kind)`: call it wherever a secret first becomes known, so it is redacted wherever it appears; `register_user_env_value(name, value)` does it for a user env value
- Seed phrases: any run of 12 or more whitespace-separated BIP-39 words is redacted whole, not only runs of a valid mnemonic length, because ordinary words before a phrase ("seed", "phrase", "word") are on the list
- `redact()` runs seed phrases before held values, so a held value that is a word of a phrase cannot split it, and a marker never joins a run (each log line is redacted twice, by the filter and then the stream, and must come out the same). A phrase span that overlaps a held value's match (for a short value, its name too) or a labelled key or secret-name value (`key`, `token`, `secret` are BIP-39 words) grows to cover it, so no part of the value is left in clear. Seed phrases run once more after held values, since a held value glued to a phrase's edge word hides that word until its marker goes in. Overlapping held matches become one marker; short values' name-anchored rules then run on that output. A quoted name needs no boundary before its quote (`password=x'token': y`); a quoted value is read ending only at its own quote kind (`{'password': "pa'ss"}`), both past escaped quotes (`\"`, as JSON writes them) and raw, and also ending at either quote, so a label it would run over is still found; the union of all readings is redacted, and a value is kept only when it is exactly one marker, so a raw value ending in `\` cannot leak or hide the next one; a held value is also matched with its `\` and `"` backslash-escaped
- A redactor failure writes `[REDACTED:unparseable]` and, once per exception type and innermost frame, a notice on the raw stderr naming them (file name and line, read without the source), never the text; building or writing the notice never raises, and a notice whose write fails is tried again by the next failure there
- Under a name containing `token`, a bare integer (`chain_data.token=42`, `token_id=7`) is an id and a `0x` address (`staking_token=0x…`) a contract, so both are kept; under `password`, `secret` or `api_key` names every value is redacted, and a quoted integer is redacted under any name
- `redact()` repeats the rules until a pass changes nothing (at most `_MAX_PASSES`), since replacing one value can bring a secret written right after it into view
- Secret names, key labels and `Bearer` values are matched with `re.ASCII` (no Unicode case folding, ASCII `\b`), but their whitespace is Python's Unicode `\s`, spelled out as `_SPACE_CHARS`; Pearl's JS redactor uses the same classes, so keep the two identical
- The rules' cases live in `operate/data/redaction_vectors.json` (fake values only, allowlisted by path in `.gitleaks.toml`); Pearl's export redactor is tested against the same file through its fixture copy `frontend/tests/electron/fixtures/redaction_fakes.json`, so change both together and update that copy

**Bridge Management (`operate/bridge/`)**
- `bridge_manager.py`: Orchestrates cross-chain token transfers; `quote_requests` quotes without touching the cached Transak/bridge bundle
- `providers/`: Relay, Mayan, native bridge and Balancer implementations. Balancer (`balancer_provider.py`) does same-chain swaps through pools listed in `BALANCER_POOLS`, e.g. xDAI -> OLAS on Gnosis, which Relay cannot route. Relay status is tracked by the quote's `requestId` via `GET /intents/status/v3`

**Funding Run (`operate/funding_run/`)**
- `manager.py`: `FundingRunManager`, a persisted, resumable state machine turning one deposit (chosen chain + token; see `docs/wallet-and-funding.md#funding-run` for where it is sent) into the destination tokens: quote (+ buffer) → receive → source leg (leftover swept as destination native) → swaps → Safe create + transfer → EIP-7702 delegation clearing. Modes `onboard`, `deposit`, `signer_gas`; one run at a time; advanced by `run_job()` scheduled after login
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
- **Transaction batching:** Safe-signed multi-transfer flows (funding loop, drains, withdrawals) execute as one Gnosis MultiSend transaction per chain. The primitives live in `operate/utils/gnosis.py` (`Transfer`, `BatchResult`, `transfer_batch_from_safe`, `send_safe_multisend_txs`); wallet-level APIs are `MasterWallet.transfer_batch` and `transfer_batch_from_safe_then_eoa`. Infeasible entries are pre-filtered (simulated via `eth_call`) and logged instead of reverting the whole batch; EOA-signed transfers cannot join a batch

## Important Conventions

- **Operate home:** `~/.olas/operate/` (or `OPERATE_HOME`) with `services/`, `keys/`, `wallets/`, `funding_runs/`, and `settings.json`
- **Service config:** `service.yaml` from open-autonomy with chain-specific `chain_configs` and IPFS hash history
- **Code exclusions:** `operate/data/` is auto-generated and excluded from linting; see `tox.ini` for mypy exclusions
- **Service allowlist:** see `docs/services-and-deployment.md#service-allowlist`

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

Version lives in `[project].version` in `pyproject.toml`, mirrored in `uv.lock`. A PR that bumps the version updates both: edit `pyproject.toml`, then run `uv lock`. `operate/__init__.py` reads it at runtime into `__version__` from the installed package metadata. Release process handled via GitHub Actions (`.github/workflows/release.yml`).
