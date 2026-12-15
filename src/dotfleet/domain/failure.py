"""Canonical actionable failures shared by controller boundaries."""

import enum

from dotfleet.domain import routing, selection


class BlockReason(enum.StrEnum):
    SOURCE_INVALID = "source-invalid"
    TARGET_BUSY = "target-busy"
    NOT_ENROLLED = "not-enrolled"
    UNREACHABLE = "unreachable"
    AUTHENTICATION_FAILURE = "authentication-failure"
    TRUST_FAILURE = "trust-failure"
    TARGET_STATE_INVALID = "target-state-invalid"
    TARGET_OBSERVATION_UNSUPPORTED = "target-observation-unsupported"
    TARGET_EXECUTION_FAILED = "target-execution-failed"


class TrustFailure(RuntimeError):
    """The selected route or account identity cannot be trusted."""


class TargetIdentityMismatch(TrustFailure):
    """The account UUID differs from the expected identity."""


class TargetCommandNotStarted(OSError):
    """The transport proved that it did not start the target command."""


class TargetUnreachable(TargetCommandNotStarted):
    """The transport could not establish a connection."""


class TargetAuthenticationFailed(TargetCommandNotStarted):
    """The transport could not authenticate to the selected account."""


class HostKeyVerificationError(TrustFailure, TargetCommandNotStarted):
    """SSH trust failed before dispatching a target command."""

    def __init__(self, destination: routing.SshDestination, detail: str) -> None:
        self.destination = destination
        self.detail = detail
        super().__init__(detail)


class TargetStateInvalid(RuntimeError):
    """Persisted target state is invalid."""


class TargetObservationUnsupported(RuntimeError):
    """Valid filesystem facts prevent the requested reconciliation."""


class TargetNotEnrolled(RuntimeError):
    """A reachable account has no persisted enrollment record."""


class TargetBusy(RuntimeError):
    """Another invocation owns the target lock; this command made no changes."""


class TargetExecutionFailed(RuntimeError):
    """A command failed without establishing a transport or trust failure."""


class TargetProtocolError(TargetExecutionFailed):
    """The target did not return a valid protocol response."""


class SshCommandTimeout(TargetProtocolError):
    """An SSH command timed out without proving that it was not dispatched."""


class DeploymentRejected(RuntimeError):
    """The rejected attempt changed no managed destination or claim."""


class DeploymentUncertain(TargetExecutionFailed):
    """The target may have accepted some decisions. Inspect before retrying."""


class DirtyWorktreeError(ValueError):
    """Default deployment requires a clean Git worktree."""

    def __init__(self, dirty_paths: tuple[str, ...]) -> None:
        self.dirty_paths = dirty_paths
        super().__init__("default deployment requires a clean Git worktree")


class UnknownRemoteError(ValueError):
    """Named remote is not registered on this controller."""

    def __init__(self, alias: selection.RemoteAlias) -> None:
        self.alias = alias
        super().__init__(f"unknown remote {alias}")


def classify_target_error(error: BaseException) -> tuple[BlockReason, str]:
    match error:
        case TrustFailure():
            reason = BlockReason.TRUST_FAILURE
        case TargetNotEnrolled():
            reason = BlockReason.NOT_ENROLLED
        case TargetObservationUnsupported():
            reason = BlockReason.TARGET_OBSERVATION_UNSUPPORTED
        case TargetAuthenticationFailed():
            reason = BlockReason.AUTHENTICATION_FAILURE
        case TargetBusy():
            reason = BlockReason.TARGET_BUSY
        case TargetCommandNotStarted():
            reason = BlockReason.UNREACHABLE
        case TargetStateInvalid() | ValueError():
            reason = BlockReason.TARGET_STATE_INVALID
        case _:
            reason = BlockReason.TARGET_EXECUTION_FAILED
    return reason, str(error)
