"""Select this account or a remote by its controller-local alias."""

import dataclasses
import re
import typing

from dotfleet import contract

_REMOTE_ALIAS = re.compile(contract.NAME_PART)


@dataclasses.dataclass(frozen=True, slots=True)
class RemoteAlias:
    """Controller-local alias for an SSH route."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str):
            raise ValueError("remote alias must be a string")
        if self.value == "self":
            raise ValueError(
                "self is reserved for the local account; choose a remote alias"
            )
        if self.value == "all":
            raise ValueError(
                "all is reserved for fleet-wide selection; choose a remote alias"
            )
        if _REMOTE_ALIAS.fullmatch(self.value) is None:
            raise ValueError(
                "use lowercase letters and digits for the remote alias, "
                "with dots, underscores or hyphens only in the middle"
            )

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        return contract.parse_text(cls, raw, where)

    def __str__(self) -> str:
        return self.value


@dataclasses.dataclass(frozen=True, slots=True)
class SelfTarget:
    def __str__(self) -> str:
        return "self"


SELF = SelfTarget()


@dataclasses.dataclass(frozen=True, slots=True)
class NamedTarget:
    alias: RemoteAlias
    expected_identity: contract.TargetIdentity | None = None

    def __str__(self) -> str:
        return str(self.alias)


type TargetSelector = SelfTarget | NamedTarget


def parse_target_selector(raw: str) -> TargetSelector:
    if raw == "self":
        return SELF
    if raw == "all":
        raise ValueError("all is reserved for fleet-wide selection")
    return NamedTarget(RemoteAlias(raw))


@dataclasses.dataclass(frozen=True, slots=True)
class AllTargets:
    @property
    def label(self) -> str:
        return "all"

    @property
    def is_self_only(self) -> bool:
        return False


ALL_TARGETS = AllTargets()


@dataclasses.dataclass(frozen=True, slots=True)
class ExplicitTargets:
    selectors: tuple[TargetSelector, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.selectors, tuple) or not self.selectors:
            raise ValueError("explicit targets require a nonempty tuple of selectors")
        if len(set(self.selectors)) != len(self.selectors):
            raise ValueError("explicit target selectors must be unique")

    @property
    def label(self) -> str:
        return "self" if self.is_self_only else "explicit"

    @property
    def is_self_only(self) -> bool:
        return self.selectors == (SELF,)


type FleetSelection = AllTargets | ExplicitTargets
DEFAULT_SELECTION: FleetSelection = ExplicitTargets((SELF,))
