"""A key path and its spelling after a destination, using JSON Pointer escapes."""

import dataclasses
import re


@dataclasses.dataclass(frozen=True, slots=True, order=True)
class KeyPath:
    segments: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.segments, tuple)
            or not self.segments
            or any(not isinstance(segment, str) for segment in self.segments)
        ):
            raise ValueError("structured key path requires a nonempty tuple of strings")

    @classmethod
    def from_pointer(cls, pointer: str) -> KeyPath:
        if not isinstance(pointer, str) or not pointer.startswith("#/"):
            raise ValueError(f"invalid key pointer {pointer!r}, expected '#/key'")
        if re.search(r"~(?![01])", pointer):
            raise ValueError(
                f"invalid escape in key pointer {pointer!r}, use ~0 for ~ and ~1 for /"
            )
        # Decode escaped slashes before tildes so ~01 remains the literal ~1.
        return cls(
            tuple(
                token.replace("~1", "/").replace("~0", "~")
                for token in pointer[2:].split("/")
            )
        )

    def to_pointer(self) -> str:
        return "#/" + "/".join(
            segment.replace("~", "~0").replace("/", "~1") for segment in self.segments
        )

    def overlaps(self, other: KeyPath) -> bool:
        shorter, longer = sorted((self.segments, other.segments), key=len)
        return longer[: len(shorter)] == shorter

    def __str__(self) -> str:
        return self.to_pointer()
