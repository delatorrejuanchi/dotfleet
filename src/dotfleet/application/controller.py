"""Select local and registered accounts for deployment, inspection, and renaming."""

from dotfleet import contract
from dotfleet.adapters import (
    cancellation,
    controller_configuration,
    target_client,
    target_transport,
)
from dotfleet.application import concurrency, outcomes, target_discovery
from dotfleet.contract import accounts
from dotfleet.domain import failure, routing, selection


class Controller:
    def __init__(
        self,
        location: accounts.AccountLocation,
        *,
        transport_factory: target_discovery.TransportFactory = (
            target_transport.OpenSshRuntimeTransport
        ),
    ) -> None:
        self.location = location
        self.transport_factory = transport_factory
        self.registry = controller_configuration.ControllerConfigurationStore(
            location.remotes_path
        )
        self._local_transport = target_transport.LocalRuntimeTransport(location)

    def rename(
        self, name: selection.RemoteAlias, new_name: selection.RemoteAlias
    ) -> None:
        self.registry.rename(name, new_name)

    def add_remote(
        self,
        route: routing.SshAccessRoute,
        name: selection.RemoteAlias | None = None,
        *,
        no_python: bool = False,
        expect_identity: contract.TargetIdentity | None = None,
    ) -> tuple[routing.Registration, selection.RemoteAlias]:
        local = target_client.probe(self._local_transport)
        definition, previous = target_discovery.attach(
            route,
            name,
            self.registry.remotes(),
            no_python=no_python,
            expect_identity=expect_identity,
            transport_factory=self.transport_factory,
        )
        try:
            # SSH may just have initialized the controller's own UUID.
            local = local or target_client.probe(self._local_transport)
            if local != definition.target_identity:
                registration = self.registry.save_verified(
                    definition, previous=previous
                )
                return registration, definition.alias
        except (OSError, ValueError, RuntimeError) as error:
            raise outcomes.RemoteSyncError(definition, error) from error
        raise ValueError(
            f"cannot add the local account as a remote target. "
            f"{route.destination} reached self (identity {local}). No route saved"
        )

    def list_remotes(self) -> tuple[routing.RemoteTarget, ...]:
        return tuple(
            sorted(self.registry.remotes().values(), key=lambda d: str(d.alias))
        )

    def forget(self, alias: selection.RemoteAlias) -> routing.SshAccessRoute:
        return self.registry.forget(alias)

    def _expand_selection(
        self, fleet_selection: selection.FleetSelection
    ) -> tuple[
        dict[selection.RemoteAlias, routing.RemoteTarget],
        tuple[selection.TargetSelector, ...],
    ]:
        if fleet_selection.is_self_only:
            return {}, (selection.SELF,)
        remotes = self.registry.remotes()
        match fleet_selection:
            case selection.AllTargets():
                selected: tuple[selection.TargetSelector, ...] = (
                    selection.SELF,
                    *(
                        selection.NamedTarget(name)
                        for name in sorted(remotes.keys(), key=str)
                    ),
                )
            case selection.ExplicitTargets(selectors):
                selected = selectors
        for item in selected:
            if isinstance(item, selection.NamedTarget):
                registration = _registered_target(remotes, item.alias)
                if (
                    item.expected_identity is not None
                    and registration.target_identity != item.expected_identity
                ):
                    raise ValueError(
                        f"{item} is registered to a different account. "
                        f"Expected {item.expected_identity}, "
                        f"found {registration.target_identity}"
                    )
        return remotes, selected

    def select_targets(
        self,
        fleet_selection: selection.FleetSelection,
    ) -> tuple[routing.TargetDefinition | outcomes.BlockedTarget, ...]:
        remotes, selected = self._expand_selection(fleet_selection)
        definitions: dict[
            selection.TargetSelector, routing.TargetDefinition | outcomes.BlockedTarget
        ] = {
            item: remotes[item.alias]
            for item in selected
            if isinstance(item, selection.NamedTarget)
        }
        if selection.SELF in selected:
            try:
                definitions[selection.SELF] = target_discovery.local_target(
                    self._local_transport
                )
            except (OSError, ValueError, RuntimeError) as error:
                definitions[selection.SELF] = outcomes.BlockedTarget.from_error(
                    selection.SELF, error, route=routing.LocalAccessRoute()
                )
        return tuple(definitions[item] for item in selected)

    def inspect_many(
        self, fleet_selection: selection.FleetSelection
    ) -> tuple[outcomes.TargetInspectionOutcome, ...]:
        """Inspect targets concurrently, returning InspectedTarget | BlockedTarget."""
        remotes, selected = self._expand_selection(fleet_selection)

        def probe(
            item: selection.TargetSelector,
            token: cancellation.Cancellation,
        ) -> outcomes.TargetInspectionOutcome:
            definition: routing.RemoteTarget | None = None
            route: routing.AccessRoute | None = None
            try:
                match item:
                    case selection.SelfTarget():
                        route = routing.LocalAccessRoute()
                        description = target_client.describe(self._local_transport)
                    case selection.NamedTarget(alias):
                        definition = remotes[alias]
                        route = definition.access_route
                        transport = self.transport_factory(route, cancellation=token)
                        description = target_client.describe(
                            transport, definition.target_identity
                        )
                return outcomes.InspectedTarget(item, route, description)
            except cancellation.CancelledError:
                raise
            except (OSError, ValueError, RuntimeError) as error:
                return outcomes.BlockedTarget.from_error(
                    item, error, definition=definition, route=route
                )

        return concurrency.map_parallel(selected, probe)


def _registered_target(
    remotes: dict[selection.RemoteAlias, routing.RemoteTarget],
    name: selection.RemoteAlias,
) -> routing.RemoteTarget:
    if name not in remotes:
        raise failure.UnknownRemoteError(name)
    return remotes[name]
