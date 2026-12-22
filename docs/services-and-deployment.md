# Services and Deployment Model

## Purpose

This document explains the OLAS-specific meaning of a service and how Olas Operate Middleware turns that protocol object into a locally running agent system.

## What an OLAS service is

Detailed answer: https://stack.olas.network/open-autonomy/get_started/what_is_an_agent_service/

In OLAS, a service is the protocol-level representation of an autonomous multi-agent system.

A service is more than a code package and more than a running process.
It combines:
- a service definition that describes the agent system,
- one or more agent identities that are allowed to operate it,
- an on-chain service identity,
- registration and bond rules,
- a deployed runtime that can execute the agent system.

The important distinction is:
- an **agent** is an autonomous software worker with a defined behavior,
- a **service** is the coordinated system that groups the agent logic, the allowed operator identities, and the protocol lifecycle needed to run that system in the OLAS stack.

## How agents relate to a service

A service is built around agent types and agent instances.

At the durable OLAS level:
- the service definition specifies which agent composition is expected,
- the service lifecycle allows compatible agent instances to be registered to that service,
- the registered agent instances become the operator set for the deployed service,
- the deployed service then runs the agent system with those participants reflected in its runtime configuration.

So the protocol does not treat a service as a single isolated bot.
It treats a service as an orchestrated agent system whose participants must be explicitly registered before deployment.

## What the middleware persists for each service

The middleware keeps a long-lived local record for each service so that it can reconcile protocol state with local runtime state.

That persisted service state includes, at a durable level:
- the selected OLAS service package reference,
- chain-specific RPC and operational configuration,
- per-chain on-chain identity such as the service NFT/service id and service-linked multisig context,
- user-selected service economics such as staking preference, bond cost, and funding requirements,
- local deployment status,
- runtime health and operability signals.

This local record is the middleware’s persistent view of the service. It is not a replacement for the protocol state, but it must stay aligned with it.

## Service coordination

Above each individual service, the middleware maintains a coordination layer for the set of locally known services.

Its stable role is to:
- create and load services from packaged OLAS service definitions,
- keep service-local state in sync with chain-specific reality,
- coordinate registration, deployment, termination, staking, and claim flows,
- expose service-level information needed by health, funding, and recovery logic.

Conceptually, each service owns its own persisted state, while the coordination layer decides how lifecycle actions are applied across services.

## Packaged service definition

An OLAS service definition exists before local deployment.

The middleware treats that definition as a packaged artifact that must be retrieved and prepared before the service can run locally.

The durable pattern is:
- the service package is fetched from content-addressed storage,
- the service definition is read from that package,
- chain-specific values and runtime parameters are injected,
- the result is turned into locally executable deployment state.

This matters because the running service is derived from the published OLAS service package, not invented ad hoc by the middleware.

Every package download is verified: its CID is recomputed with the registry's hashing settings, and a download that does not hash to the requested CID is deleted before anything is moved, read or replaces the stored package.

## Accepted service packages

The create and update API accept a service package only from a trusted agent release. A create, or an update whose resulting hash or `agent_release` (owner, name or version; `is_aea` alone does not count) differs from the stored one, is checked before any download:
- `agent_release` names a repository in `TRUSTED_AGENT_REPOS` (`operate/constants.py`), compared case-insensitively,
- GitHub shows its release (`releases/tags/<version>`, unauthenticated, never from a cache): published, not a draft and, outside Pearl RC builds, not a prerelease,
- the hash is the value of a `service/…` entry in the `dev` section of `packages/packages.json` at that tag.

A refusal is a `400` `SERVICE_PACKAGE_NOT_ALLOWED`; a lookup GitHub does not answer (network error, timeout, 5xx, rate limit, unreadable `packages.json`) is the download-failure `502`. An update keeping both the hash and the release makes no GitHub request (it still downloads its package again from IPFS, as every update does), so settings edits and the start-time env sync work while GitHub is unreachable, and nothing already stored is checked again: a service whose release is later deleted or marked prerelease keeps starting and accepting such updates. Adding an agent repository is a middleware release.

Agents.fun (`valory-xyz/meme-ooorr`) and Pett AI (`valory-xyz/pettai-agent`) are not in `TRUSTED_AGENT_REPOS`: a create or package change for either is refused; stop and withdraw send neither.

A Pearl RC build accepts prereleases only when the file named by `RC_BUILD_MARKER` (`operate/constants.py`) is at the root of its PyInstaller bundle, which Pearl's release workflows add only for `-rc<N>` tags. Nothing at runtime turns it on; a source run (development, Quickstart, tests) refuses prereleases.

The env rule, per variable the API is sent, applied after the package has been downloaded and verified and before anything is stored or replaced; for an unchanged hash, to the stored package without downloading it (to the fresh download instead when the stored `service.yaml` is unreadable):
- the name is that of a value in the package's `service.yaml` override documents that is exactly one named `${NAME…}` placeholder (placeholders with no name, or inside other text, do not count),
- the name is not one that changes the middleware's own process (`FORBIDDEN_ENV_NAMES` / `FORBIDDEN_ENV_PREFIXES` in `operate/services/service_env.py`, matched case-insensitively),
- the value is a string of at most `ENV_VALUE_MAX_BYTES` (`operate/services/service_env.py`) in UTF-8. Provision types and fixed values are not compared.

`ServiceManager.create` and `update` apply the env rule unless passed `check_env=False`, which Quickstart, `load_or_create` and fund recovery's stub services pass, so it does not apply to them. Every build, Quickstart included, refuses a stored service that sets one of the forbidden names, naming the variable.

### Agent releases

A release of a repository already in `TRUSTED_AGENT_REPOS` needs no middleware change: publish the agent's GitHub release, then update the template's `hash` and `agent_release` in Pearl, as in *Agent Releases* of Pearl's [agent integration checklist](https://github.com/valory-xyz/olas-operate-app/blob/staging/docs/agent-integration-checklist.md#agent-releases). A variable Pearl sets must be declared by the package first.

## On-chain service lifecycle

Details: https://stack.olas.network/protocol/life_cycle_of_a_service/#terminated-bonded

The middleware models the OLAS protocol lifecycle of a service separately from local runtime state.

The durable on-chain states are:
- **NON_EXISTENT** — the service does not yet exist on-chain.
- **PRE_REGISTRATION** — the service has been created on-chain and has a service identity, but agent instances are not yet actively being registered.
- **ACTIVE_REGISTRATION** — agent instances can be registered to the service.
- **FINISHED_REGISTRATION** — the registration window has ended and the operator set is fixed for this deployment cycle.
- **DEPLOYED** — the service is deployed on-chain and is considered active in the protocol.
- **TERMINATED_BONDED** — the service has been terminated, but bonded assets are still locked.

Once all agent instances are unbonded, the service returns to a pre-registration-style state for a future lifecycle round.

## Local deployment lifecycle

The middleware also tracks a separate local deployment lifecycle for the service runtime.

The concrete local deployment states exposed by `DeploymentStatus` are:
- built,
- deploying,
- deployed,
- stopping,
- stopped.

Conceptually, a service may also be absent before a build exists or removed after local cleanup, but those are not named `DeploymentStatus` enum values.

These states answer a different question from the on-chain lifecycle.
They describe whether the middleware has already prepared and launched the runtime environment for the service on the local machine.

So two truths can exist at once:
- the protocol may consider the service deployed or terminated on-chain,
- the local runtime may still be building, stopped, or deleted.

## Deployment path

Deployment is the bridge between the OLAS service definition, the OLAS protocol lifecycle, and the local runtime.

The stable path is:

`packaged OLAS service definition → local service record → on-chain registration/deployment progress → service staking → local runtime preparation → running agent system`

In practical terms this means:
- the middleware first knows which OLAS service package it is dealing with,
- then it reconciles the service’s per-chain protocol state and stakes its NFT in a staking program if required by the service definition,
- then it prepares the local execution environment using the service definition (a host build runs in a child process given the service's env variables, so the middleware's own environment never changes),
- then it runs the service locally with chain-aware runtime parameters derived from the service’s registered participants and on-chain context.

Agents never receive the account password. Each start makes a fresh 256-bit secret in memory, writes the agent's key copy in the deployment folder encrypted with that secret (owner-only file permissions on macOS and Linux), and passes the secret where the agent expects its key password: on stdin for runners that take `--password-stdin`, otherwise as `--password` (AEA agents get it in `add-key`, `issue-certificates` and `run`). A non-AEA runner's `agent_release.password_stdin`, when the template sets it to a boolean, decides this with no runner launch. Without it, one `--help` probe (60 s timeout) decides, and its result is stored next to the runner as `<runner>.capabilities.json` with the runner's sha256, so a later start, even after a restart, launches nothing until a new runner is downloaded. A probe that times out or cannot launch fails the start (the deploy request answers with an error and the service stays built, not deployed) and never falls back to `--password`; a probe that exits non-zero without listing the flag falls back to `--password` and is not stored. `password_stdin` is stored and returned as sent, and changing only it is not a package-source change. An account password given through the environment (`OPERATE_USER_PASSWORD`, or `OPERATE_PASSWORD` and `OLD_OPERATE_PASSWORD` for unattended quickstart) is removed from it once read, and those variables are also dropped from the environment of the agent, its build, its `--help` probe, the `pip install` and dependency install of a host-Python deployment, the aea commands that set it up, and tendermint. The keys in `keys/` stay encrypted with the account password. A host build removes the keys JSON it writes to the service folder, and at startup the middleware removes the key copies of every service that is not running.

Every build also sets `AGENT_RELEASE_VERSION` to the service's `agent_release.repository.version` (the release tag the template pins), so the service's `service.yaml` can read the release it runs. A service with no release version gets no variable, neither one inherited from the middleware's own environment nor a service variable of that name, and its own default applies; a stored `repository` or `version` that is present but unusable (wrong type, or an empty version) is logged as a warning. The prestart check reads the service's `service.yaml` with the same variable.

## Staking and bonding relationship

In this middleware, staking is one part of a service’s on-chain operating context.

At the service-model level, that means:
- a service may operate with or without a staking program,
- the staking choice changes what bond, deposit, and funding obligations the service has,
- staking remains connected to service funding and lifecycle actions.

The deeper staking model and its economic consequences are described in `docs/staking-and-onchain-model.md`.

## Runtime maintenance after deployment

For the middleware, deployment is not the end of service management.

Once a service is running, the middleware continues to maintain it through recurring background work.

Two durable maintenance loops matter most:
- health observation,
- funding and reward-maintenance flows.

That ongoing maintenance includes:
- persisting runtime health signals produced by the running service,
- using those signals to judge whether the service is still operable,
- periodically performing service-aware funding and reward-claim work.

So the middleware treats a service as a long-lived operated system, not as a one-time launch.

## Long-lived OLAS service invariants

The following are intended to remain true even if implementation details change:

- An OLAS service is the protocol-level representation of an autonomous agent system.
- A service is distinct from an individual agent; it organizes agent participation and lifecycle at the system level.
- On-chain service state and local deployment state are different concepts and must be tracked separately.
- Service packages are retrieved from published artifacts and turned into local runtime state.
- Registered agent instances and service-linked multisig context matter to how a deployed service runs.
- Staking, bonding, funding, and reward flows are service-level operational concerns.
- Health and operability maintenance continue after the initial deployment succeeds.

## What is intentionally not in scope here

This document does not describe:
- endpoint-by-endpoint service APIs,
- command-by-command deployment procedures,
- every smart-contract call involved in service lifecycle actions,
- temporary operational workarounds.
