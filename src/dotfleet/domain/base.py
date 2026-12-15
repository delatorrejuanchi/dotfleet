"""Small validated values shared by the domain model."""

import dataclasses

from dotfleet import contract


@dataclasses.dataclass(frozen=True, slots=True)
class GitObjectOid:
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not contract.GIT_OBJECT_ID.fullmatch(
            self.value
        ):
            raise ValueError(
                "Git object OID must be a lowercase SHA-1 or SHA-256 value"
            )

    def __str__(self) -> str:
        return self.value


class CommitOid(GitObjectOid):
    """Identity of one committed source revision."""

    __slots__ = ()


@dataclasses.dataclass(frozen=True, slots=True)
class CommitSelector:
    """Nonempty Git expression resolved to one commit at the source boundary."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value or "\x00" in self.value:
            raise ValueError("commit selector must be nonempty and NUL-free")

    def __str__(self) -> str:
        return self.value
