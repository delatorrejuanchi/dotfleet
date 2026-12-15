"""Select this account and attach to verified enrollments over native SSH."""

import collections.abc
import typing

from dotfleet import contract
from dotfleet.adapters import (
    cancellation,
    target_client,
    target_protocol,
    target_transport,
)
from dotfleet.application import outcomes
from dotfleet.domain import routing, selection


class TransportFactory(typing.Protocol):
    def __call__(
        self,
        route: routing.SshAccessRoute,
        /,
        *,
        cancellation: cancellation.Cancellation | None = None,
    ) -> target_client.RuntimeTransport: ...


def local_target(
    transport: target_transport.LocalRuntimeTransport,
) -> routing.LocalTarget:
    """A fresh account receives its proposed identity only at deploy."""
    identity = target_client.probe(transport) or contract.TargetIdentity.generate()
    return routing.LocalTarget(identity)


def _default_alias(
    destination: routing.SshDestination,
) -> selection.RemoteAlias | None:
    """Default a fresh remote's name to DEST only when DEST is a plain SSH alias."""
    raw = str(destination)
    if any(ch in raw for ch in "@:."):
        return None
    try:
        return selection.RemoteAlias(raw)
    except ValueError:
        return None


def attach(
    route: routing.SshAccessRoute,
    name: selection.RemoteAlias | None,
    registered: collections.abc.Mapping[selection.RemoteAlias, routing.RemoteTarget],
    *,
    no_python: bool = False,
    expect_identity: contract.TargetIdentity | None = None,
    transport_factory: TransportFactory = target_transport.OpenSshRuntimeTransport,
) -> tuple[routing.RemoteTarget, routing.RemoteTarget | None]:
    """Initialize only a new route without an expected account identity."""
    by_destination = next(
        (
            d
            for d in registered.values()
            if d.access_route.destination == route.destination
        ),
        None,
    )
    by_identity = next(
        (d for d in registered.values() if d.target_identity == expect_identity), None
    )
    known = by_destination or by_identity
    alias = name or (known.alias if known else _default_alias(route.destination))
    if alias is None:
        raise outcomes.RemoteNeedsNameError(route)
    previous = registered.get(alias)
    for match in (by_destination, by_identity):
        if match is not None and match != previous:
            raise ValueError(
                f"account already registered as {match.alias}. "
                "Check saved routes with dotfleet target list"
            )
    if previous is not None:
        if expect_identity is not None and previous.target_identity != expect_identity:
            raise ValueError(
                f"saved identity {previous.target_identity} for {alias} "
                f"does not match expected {expect_identity}"
            )
        expect_identity = previous.target_identity
        if route.python is None and not no_python:
            route = routing.SshAccessRoute(
                route.destination, previous.access_route.python
            )

    transport = transport_factory(route)
    if expect_identity is None:
        identity = target_client.attach(transport)
        for remote in registered.values():
            if remote.target_identity == identity:
                raise ValueError(
                    f"account already registered as {remote.alias}. "
                    f"Refresh its route with --name {remote.alias}"
                )
    else:
        target_protocol.verify_account(expect_identity, target_client.probe(transport))
        identity = expect_identity
    return routing.RemoteTarget(alias, identity, route), previous
