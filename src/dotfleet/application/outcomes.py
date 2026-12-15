"""Unified target inspection outcomes and structured application errors."""

import dataclasses

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import (
    failure,
    key_path,
    observation,
    routing,
    selection,
    transition,
)


class RemoteSyncError(RuntimeError):
    """The remote identity is known but saving the verified route failed."""

    def __init__(self, remote: routing.RemoteTarget, cause: BaseException) -> None:
        self.remote = remote
        super().__init__(
            f"verified account {remote.target_identity} but could not confirm "
            f"the route as {str(remote.alias)!r} ({cause})"
        )


class RemoteNeedsNameError(ValueError):
    def __init__(self, route: routing.SshAccessRoute) -> None:
        super().__init__(f"choose an alias for {route.destination} on this controller")


@dataclasses.dataclass(frozen=True, slots=True)
class BlockedTarget:
    """One selected target that failed discovery, inspection, or compilation."""

    selector: selection.TargetSelector
    reason: failure.BlockReason
    detail: str
    target_identity: contract.TargetIdentity | None = None
    route: routing.AccessRoute | None = None
    host_key_destination: routing.SshDestination | None = None

    @classmethod
    def from_error(
        cls,
        selector: selection.TargetSelector,
        error: BaseException,
        *,
        definition: routing.TargetDefinition | None = None,
        route: routing.AccessRoute | None = None,
    ) -> BlockedTarget:
        reason, detail = failure.classify_target_error(error)
        return cls(
            selector=selector,
            reason=reason,
            detail=detail,
            target_identity=None if definition is None else definition.target_identity,
            route=route if definition is None else definition.access_route,
            host_key_destination=(
                error.destination
                if isinstance(error, failure.HostKeyVerificationError)
                else None
            ),
        )


class UnmatchedDestinationError(ValueError):
    """A diff filter matched no destination on the inspected accounts."""

    def __init__(
        self,
        destination: filesystem.DestinationPath,
        unprepared: tuple[BlockedTarget, ...],
    ) -> None:
        self.destination = destination
        self.unprepared = unprepared
        super().__init__(
            f"path filter {str(destination)!r} matched no destination "
            "on the inspected accounts"
        )


@dataclasses.dataclass(frozen=True, slots=True)
class InspectedTarget:
    selector: selection.TargetSelector
    route: routing.AccessRoute
    description: observation.TargetDescription


type TargetInspectionOutcome = InspectedTarget | BlockedTarget


@dataclasses.dataclass(frozen=True, slots=True)
class OperationRef:
    destination: filesystem.DestinationPath
    action: transition.FilesystemAction
    removed_paths: tuple[key_path.KeyPath, ...]

    @staticmethod
    def from_operation(
        operation: transition.FilesystemOperation,
    ) -> OperationRef:
        removed = (
            operation.removed_paths
            if isinstance(operation, transition.WriteFile)
            else ()
        )
        if isinstance(operation, transition.WriteFile | transition.SetFileMode):
            return FileOperationRef(
                operation.destination,
                operation.action,
                removed,
                operation.expected.mode,
                operation.mode,
            )
        return OperationRef(operation.destination, operation.action, removed)


@dataclasses.dataclass(frozen=True, slots=True)
class FileOperationRef(OperationRef):
    """Every operation that leaves a regular file specifies its exact mode."""

    installed_mode: filesystem.ObservedMode | None
    new_mode: filesystem.FileMode
