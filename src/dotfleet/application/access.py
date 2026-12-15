"""Inspect and deploy to accounts over their selected route."""

from dotfleet import contract
from dotfleet.adapters import cancellation, target_client, target_transport
from dotfleet.application import fleet, target_discovery
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import failure, routing


class AccessResolver:
    """Reach a target on behalf of one source that deploys or enrolls there."""

    def __init__(
        self,
        source_id: contract.SourceId,
        location: accounts.AccountLocation,
        *,
        transport_factory: target_discovery.TransportFactory = (
            target_transport.OpenSshRuntimeTransport
        ),
    ) -> None:
        self._source_id = source_id
        self._local_transport = target_transport.LocalRuntimeTransport(location)
        self._transport_factory = transport_factory

    def __call__(
        self,
        definition: routing.TargetDefinition,
        desired_destinations: tuple[filesystem.DestinationPath, ...],
        *,
        cancel: cancellation.Cancellation | None = None,
    ) -> fleet.SelectedTarget:
        enrollment = accounts.TargetEnrollment(
            self._source_id, definition.target_identity
        )
        route = definition.access_route
        try:
            if isinstance(route, routing.LocalAccessRoute):
                client = target_client.TargetClient(
                    self._local_transport, enrollment, local=True
                )
            else:
                client = target_client.TargetClient(
                    self._transport_factory(route, cancellation=cancel), enrollment
                )
            inspection = client.inspect(desired_destinations)
        except failure.TargetNotEnrolled as error:
            if isinstance(route, routing.SshAccessRoute):
                raise failure.TrustFailure(
                    f"{error}; verify the registered account before reattaching"
                ) from error
            raise failure.TargetNotEnrolled(
                f"{route.kind}: {error}; expected "
                f"source_id={str(enrollment.source_id)!r}, "
                f"target_identity={str(enrollment.target_identity)!r}"
            ) from error
        except ValueError as error:
            raise failure.TargetStateInvalid(str(error)) from error
        return fleet.SelectedTarget(client, inspection)
