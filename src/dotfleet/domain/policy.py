"""Explicit choices for files and individual keys."""

import collections.abc
import dataclasses
import enum
import itertools
import re
import types

from dotfleet.contract import filesystem
from dotfleet.domain.key_path import KeyPath


class ContentChoice(enum.StrEnum):
    """Side chosen when resolving a conflict or explicit override."""

    SOURCE = "source"
    INSTALLED = "installed"


def format_key_spec(
    destination: filesystem.DestinationPath, path: KeyPath | None = None
) -> str:
    name = str(destination).replace("#", "##")
    if name.startswith("-"):
        name = "./" + name
    return name if path is None else name + path.to_pointer()


def _split_spec(raw: str) -> tuple[filesystem.DestinationPath, str | None]:
    """Only a destination escapes #. The pointer has its own escaping rules."""
    match = re.fullmatch(r"((?:[^#]|##)*)(#/.*)?", raw, re.DOTALL)
    if match is None:
        raise ValueError(
            f"invalid path {raw!r}. Use ## for a literal # in a filename. "
            "Only choices accept PATH#/key/subkey"
        )
    name, pointer = match.groups()
    return filesystem.DestinationPath(
        name.removeprefix("./").replace("##", "#")
    ), pointer


def parse_destination(raw: str) -> filesystem.DestinationPath:
    destination, pointer = _split_spec(raw)
    if pointer is not None:
        raise ValueError(f"expected a destination, not a key: {raw!r}")
    return destination


@dataclasses.dataclass(frozen=True, slots=True)
class ChoiceRule:
    destination: filesystem.DestinationPath
    key_path: KeyPath | None
    choice: ContentChoice

    @property
    def spec(self) -> str:
        return format_key_spec(self.destination, self.key_path)

    def overlaps(self, other: ChoiceRule) -> bool:
        """A file choice excludes all key choices at that destination."""
        if self.destination != other.destination:
            return False
        if self.key_path is None or other.key_path is None:
            return True
        return self.key_path.overlaps(other.key_path)

    @property
    def sort_key(self) -> tuple[filesystem.DestinationPath, tuple[str, ...], str]:
        segments = self.key_path.segments if self.key_path else ()
        return self.destination, segments, self.choice.value


def parse_choice_rule(raw: str, choice: ContentChoice) -> ChoiceRule:
    """Parse PATH or PATH#/key into a typed choice rule."""
    destination, pointer = _split_spec(raw)
    key = KeyPath.from_pointer(pointer) if pointer is not None else None
    return ChoiceRule(destination, key, choice)


@dataclasses.dataclass(frozen=True, slots=True)
class ResolutionPolicy:
    """Explicit choices for a plan or deploy run."""

    rules: tuple[ChoiceRule, ...] = ()

    def __post_init__(self) -> None:
        rules = tuple(sorted(self.rules, key=lambda rule: rule.sort_key))
        object.__setattr__(self, "rules", rules)
        # Sorting places a parent immediately before its first selected descendant.
        for rule, other in itertools.pairwise(rules):
            if not rule.overlaps(other):
                continue
            if rule == other:
                raise ValueError(f"duplicate choice for {rule.spec}")
            if rule.key_path == other.key_path:
                raise ValueError(f"conflicting choices for {rule.spec}")
            if rule.key_path is None:
                raise ValueError(
                    f"cannot mix file and key choices for {rule.destination}"
                )
            raise ValueError(f"overlapping key pointers in {rule.destination}")

    @classmethod
    def parse(
        cls,
        *,
        use_source: tuple[str, ...] = (),
        keep_installed: tuple[str, ...] = (),
    ) -> ResolutionPolicy:
        return cls(
            tuple(
                parse_choice_rule(raw, choice)
                for choice, paths in (
                    (ContentChoice.SOURCE, use_source),
                    (ContentChoice.INSTALLED, keep_installed),
                )
                for raw in paths
            ),
        )

    def by_destination(self) -> dict[filesystem.DestinationPath, DestinationChoices]:
        return {
            dest: DestinationChoices.from_rules(rules)
            for dest, rules in _group(self.rules).items()
        }

    def replacing(
        self, answers: tuple[ChoiceRule, ...]
    ) -> collections.abc.Iterator[ChoiceRule]:
        """Keep earlier choices except for the branches addressed by new answers."""
        replacements = _group(answers)
        for rule in self.rules:
            other = replacements.get(rule.destination, ())
            if not any(rule.overlaps(answer) for answer in other):
                yield rule
        yield from answers


def _group(
    rules: tuple[ChoiceRule, ...],
) -> dict[filesystem.DestinationPath, list[ChoiceRule]]:
    grouped: dict[filesystem.DestinationPath, list[ChoiceRule]] = {}
    for rule in rules:
        grouped.setdefault(rule.destination, []).append(rule)
    return grouped


DEFAULT_POLICY = ResolutionPolicy()


@dataclasses.dataclass(frozen=True, slots=True)
class DestinationChoices:
    """One file choice or a set of disjoint key choices."""

    file: ChoiceRule | None
    keys: collections.abc.Mapping[KeyPath, ChoiceRule]

    @classmethod
    def from_rules(cls, rules: list[ChoiceRule]) -> DestinationChoices:
        file = None
        keys: dict[KeyPath, ChoiceRule] = {}
        for rule in rules:
            if rule.key_path is None:
                file = rule
            else:
                keys[rule.key_path] = rule
        return cls(file, types.MappingProxyType(keys))

    def __post_init__(self) -> None:
        if self.file and self.keys:
            raise ValueError("cannot combine a file choice with a key choice")


NO_CHOICES = DestinationChoices(None, types.MappingProxyType({}))


class InvalidChoice(ValueError):
    """An explicit rule cannot be interpreted on this account."""

    def __init__(self, rule: ChoiceRule, reason: str) -> None:
        self.rule = rule
        super().__init__(reason)
