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

"""Shared exception classes for the operate package."""

import typing as t
from http import HTTPStatus

from autonomy.chain.exceptions import ChainInteractionError

from operate.constants import ZERO_ADDRESS
from operate.ledger.profiles import DEFAULT_EOA_TOPUPS
from operate.operate_types import Chain


class InsufficientFundsException(Exception):
    """Insufficient funds exception carrying the chain where gas is missing."""

    def __init__(self, msg: str, chain: str) -> None:
        """Initialise with message and the chain where gas was insufficient."""
        super().__init__(msg, chain)
        self.chain = chain

    def __str__(self) -> str:
        """Return only the human-readable message, not the full args tuple."""
        return self.args[0]

    def to_error_fields(self) -> t.Dict:
        """Return structured error fields for merging into a JSONResponse body."""
        return {
            "error_code": "INSUFFICIENT_SIGNER_GAS",
            "chain": self.chain,
            "prefill_amount_wei": str(
                DEFAULT_EOA_TOPUPS[Chain(self.chain)][ZERO_ADDRESS]
            ),
        }


class TransactionReverted(ChainInteractionError):
    """A mined transaction that moved nothing."""

    def __init__(self, message: str, tx_hash: str) -> None:
        """Initialise with message and the hash of the reverted transaction."""
        super().__init__(message, tx_hash)
        self.tx_hash = tx_hash

    def __str__(self) -> str:
        """Return only the message, not the full args tuple."""
        return self.args[0]


class DrainIncompleteError(ChainInteractionError):
    """A drain that stopped early; ``moved`` is what it moved before that."""

    def __init__(self, message: str, moved: t.Dict[str, int]) -> None:
        """Initialise with message and the amounts moved per asset."""
        super().__init__(message, moved)
        self.moved = moved

    def __str__(self) -> str:
        """Return only the message, not the full args tuple."""
        return self.args[0]


class InvalidDestinationError(ValueError):
    """A destination that funds must not be sent to."""

    error_code: t.ClassVar[str] = "INVALID_DESTINATION"


class StakingLockedError(RuntimeError):
    """The service can't be decommissioned because its stake can't be withdrawn yet."""


class ServicePackageDownloadError(Exception):
    """The service package, or the agent release that vouches for it, could not be fetched, verified or read."""

    def to_error_fields(self) -> t.Dict:
        """Return structured error fields for merging into a JSONResponse body."""
        return {"error_code": "SERVICE_PACKAGE_DOWNLOAD_FAILED"}


class PackageCidMismatchError(ServicePackageDownloadError):
    """A downloaded package does not hash to the requested CID."""


class PackageFilesOutsideCidError(ServicePackageDownloadError):
    """A downloaded package holds files its CID does not cover."""


class PackageOutsideTargetDirError(ServicePackageDownloadError):
    """A downloaded package is not named as a directory in its target directory."""


class PackageServiceConfigError(ServicePackageDownloadError):
    """A package's service.yaml is missing or not readable YAML."""


class AgentReleaseLookupError(ServicePackageDownloadError):
    """The agent release or its packages.json could not be read."""


class ServicePackageNotAllowedError(Exception):
    """The service package is not a service of a trusted, accepted agent release."""

    error_code: t.ClassVar[str] = "SERVICE_PACKAGE_NOT_ALLOWED"
    public_message: t.ClassVar[str] = (
        "The service package is not from a trusted, accepted agent release."
    )

    def to_error_fields(self) -> t.Dict:
        """Return structured error fields for merging into a JSONResponse body."""
        return {"error_code": self.error_code}


class EnvVariableNotAllowedError(Exception):
    """A service env variable is not allowed: its name is forbidden or not declared by its package, or its value is not a string within the size cap."""

    error_code: t.ClassVar[str] = "ENV_VARIABLE_NOT_ALLOWED"
    public_message: t.ClassVar[str] = (
        "A service environment variable is not allowed. Please check the logs."
    )

    def __init__(self, variable: str, reason: str) -> None:
        """Initialize the error."""
        super().__init__(variable, reason)
        self.variable = variable

    def __str__(self) -> str:
        """Return the message naming the variable."""
        return f"Environment variable '{self.args[0]}' {self.args[1]}."

    def to_error_fields(self) -> t.Dict:
        """Return structured error fields for merging into a JSONResponse body."""
        return {"error_code": self.error_code, "variable": self.variable}


class RecoveryModuleNotEnabledError(Exception):
    """The service Safe still lacks the recovery module, so it cannot be reused."""

    error_code: t.ClassVar[str] = "RECOVERY_MODULE_NOT_ENABLED"

    def to_error_fields(self) -> t.Dict:
        """Return structured error fields for merging into a JSONResponse body."""
        return {"error_code": self.error_code}


class SafeTransactionWouldRevertError(ChainInteractionError):
    """A Safe transaction was simulated as reverting, so it was not sent."""

    error_code: t.ClassVar[str] = "TRANSACTION_WOULD_REVERT"

    def to_error_fields(self) -> t.Dict:
        """Return structured error fields for merging into a JSONResponse body."""
        return {"error_code": self.error_code}


class AgentCouldNotEnableRecoveryModuleError(RecoveryModuleNotEnabledError):
    """The Agent EOA owns the service Safe and its enableModule failed."""

    error_code = "AGENT_COULD_NOT_ENABLE_RECOVERY_MODULE"


class RetiredStakingProgramError(Exception):
    """The staking program is retired."""

    error_code: t.ClassVar[str] = "RETIRED_STAKING_PROGRAM"

    def __init__(self, staking_program_id: str) -> None:
        """Initialize the error."""
        super().__init__(self.message_for(staking_program_id))
        self.staking_program_id = staking_program_id

    @staticmethod
    def message_for(staking_program_id: str) -> str:
        """Return the message, shared by ``str(e)`` and the response body."""
        return f"Staking program {staking_program_id} is retired."

    def to_response_body(self) -> t.Dict:
        """Return the full response body, `error` included, unlike `to_error_fields`."""
        return {
            "error": self.message_for(self.staking_program_id),
            "error_code": self.error_code,
            "staking_program_id": self.staking_program_id,
        }


class BackupOwnerError(Exception):
    """A backup owner was refused; the text is for the log."""

    error_code: t.ClassVar[str]
    public_message: t.ClassVar[str]
    http_status: t.ClassVar[HTTPStatus] = HTTPStatus.BAD_REQUEST

    def to_response_body(self) -> t.Dict:
        """Response body for this refusal."""
        return {"error": self.public_message, "error_code": self.error_code}


class BackupOwnerNotLinkedError(BackupOwnerError):
    """The backup owner is neither the linked one nor allowed without one."""

    error_code = "BACKUP_OWNER_NOT_LINKED"
    public_message = "This backup wallet can't be used for a new Pearl Safe."


class BackupOwnerCheckFailedError(BackupOwnerError):
    """The existing Safes' owners could not be read to check the backup owner."""

    error_code = "BACKUP_OWNER_CHECK_FAILED"
    public_message = "Couldn't check the backup wallet. Please try again."
    http_status = HTTPStatus.SERVICE_UNAVAILABLE


class BackupOwnerInvalidError(BackupOwnerError):
    """The backup owner is not an address, or is the Master EOA itself."""

    error_code = "BACKUP_OWNER_INVALID"
    public_message = "The backup wallet address is not valid."


class BackupOwnerChangedError(BackupOwnerError):
    """A funding run's backup owner is no longer the linked one."""

    error_code = "BACKUP_OWNER_CHANGED"
    public_message = "The backup wallet changed after this funding started."
