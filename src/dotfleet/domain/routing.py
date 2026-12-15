"""Controller-local routes to identified accounts."""

import dataclasses
import enum
import typing

from dotfleet import contract
from dotfleet.domain import selection


@dataclasses.dataclass(frozen=True, slots=True)
class SshDestination:
    """OpenSSH destination passed directly to ssh (alias, host, or user@host)."""

    value: str

    def __post_init__(self) -> None:
        if (
            not self.value
            or self.value.startswith("-")
            or any(ch.isspace() or not ch.isprintable() for ch in self.value)
        ):
            raise ValueError(
                "SSH destination must be nonempty, printable, whitespace-free, "
                "and must not start with '-'"
            )

    def __str__(self) -> str:
        return self.value


@dataclasses.dataclass(frozen=True, slots=True)
class LocalAccessRoute:
    kind: typing.Literal["local"] = dataclasses.field(default="local", init=False)


@dataclasses.dataclass(frozen=True, slots=True)
class SshAccessRoute:
    destination: SshDestination
    python: str | None = None
    kind: typing.Literal["ssh"] = dataclasses.field(default="ssh", init=False)

    def __post_init__(self) -> None:
        if self.python is not None and (
            not self.python.startswith("/")
            or self.python.rsplit("/", 1)[-1] in {"", ".", ".."}
            or not self.python.isprintable()
        ):
            raise ValueError("remote Python must be an absolute executable path")


type AccessRoute = LocalAccessRoute | SshAccessRoute


@dataclasses.dataclass(frozen=True, slots=True)
class LocalTarget:
    target_identity: contract.TargetIdentity
    access_route: typing.ClassVar = LocalAccessRoute()
    selector: typing.ClassVar = selection.SELF


@dataclasses.dataclass(frozen=True, slots=True)
class RemoteTarget:
    alias: selection.RemoteAlias
    target_identity: contract.TargetIdentity
    access_route: SshAccessRoute

    @property
    def selector(self) -> selection.NamedTarget:
        # A command derived from a known route must still select this account
        # if the alias gets reused.
        return selection.NamedTarget(self.alias, self.target_identity)


TargetDefinition = LocalTarget | RemoteTarget


class Registration(enum.StrEnum):
    ADDED = "added"
    UNCHANGED = "unchanged"
    REFRESHED = "refreshed"
