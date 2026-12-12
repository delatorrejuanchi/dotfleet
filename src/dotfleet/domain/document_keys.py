"""The keys a source declares and the part of a document they describe."""

import typing
from collections.abc import Iterable, Iterator, Mapping

from dotfleet import contract
from dotfleet.domain import structured
from dotfleet.domain.key_path import KeyPath
from dotfleet.domain.resolution import Unresolved

# Missing and JSON null are distinct, including in accepted history.
MISSING = object()


def value_at(value: object, path: tuple[str, ...]) -> object:
    for key in path:
        if not isinstance(value, Mapping) or key not in value:
            return MISSING
        value = typing.cast(Mapping[str, object], value)[key]
    return value


def accepted_child(declared: object, accepted: object, key: str) -> object:
    """Return the child's baseline or why it needs a decision of its own."""
    if isinstance(accepted, Mapping):
        if isinstance(declared, contract.Digest):
            # Keeping a table against a scalar accepted only its presence.
            return Unresolved.SOURCE_CHANGED
        return accepted.get(key, MISSING)
    if isinstance(declared, Mapping) and declared:
        # A kept scalar hid the earlier children, never a new sibling.
        if key not in declared or accepted is MISSING:
            return MISSING
    elif declared is MISSING and accepted is MISSING:
        return MISSING
    # A decision about an ancestor covers every level of the expansion.
    return accepted if isinstance(accepted, Unresolved) else Unresolved.LOCAL_EDIT


def hidden_by_parent(declared: object, accepted: object, path: tuple[str, ...]) -> bool:
    for key in path:
        accepted = accepted_child(declared, accepted, key)
        declared = (
            declared.get(key, MISSING) if isinstance(declared, Mapping) else MISSING
        )
    return isinstance(accepted, Unresolved)


def declares_value(scope: object) -> bool:
    """Scalars and arrays declare a value. An empty mapping declares presence."""
    return scope is not MISSING and not isinstance(scope, Mapping)


def unmanaged_count(previous: object, desired: object, installed: object) -> int:
    """Count the topmost installed keys a replacement cannot discard."""
    if not isinstance(installed, Mapping):
        if installed is MISSING or declares_value(previous) or declares_value(desired):
            return 0
        return 1  # The parent itself is outside both declarations.
    if not isinstance(previous, Mapping):
        # An atomic key owns no children when replaced with a mapping.
        return len(installed)
    declared = typing.cast(Mapping[object, object], previous)
    count = 0
    for key, child in installed.items():
        if key not in declared:
            count += 1
        elif child == {} and isinstance(declared[key], Mapping) and declared[key]:
            # A declaration of children never owns an empty parent.
            count += 1
        else:
            count += unmanaged_count(declared[key], MISSING, child)
    return count


def project_value(scope: object, value: object) -> object:
    """Return only what this declaration can compare and remember."""
    if not isinstance(value, Mapping):
        return value
    if not isinstance(scope, Mapping) or not scope:
        return {}  # Only presence is visible, never private children.
    # Private children can create or remove a parent with no managed values.
    return (
        project(
            typing.cast(Mapping[str, object], scope),
            typing.cast(Mapping[str, object], value),
        )
        or MISSING
    )


def project(
    owned: Mapping[str, object], actual: Mapping[str, object]
) -> dict[str, object]:
    return {
        key: value
        for key, scope in owned.items()
        if (value := project_value(scope, actual.get(key, MISSING))) is not MISSING
    }


def fingerprint(kind: contract.ResourceKind, value: object) -> object:
    """Preserve names down to the smallest independently editable value."""
    if value is MISSING:
        return MISSING
    if isinstance(value, Mapping):
        return fingerprints(kind, typing.cast(Mapping[str, object], value))
    return contract.Digest.of_json(
        structured.comparison_value(
            value, json_numbers=kind is contract.ResourceKind.JSON
        )
    )


def fingerprints(
    kind: contract.ResourceKind, values: Mapping[str, object]
) -> dict[str, object]:
    return {key: fingerprint(kind, value) for key, value in values.items()}


def leaves(value: object, path: tuple[str, ...] = ()) -> tuple[tuple[str, ...], ...]:
    if not isinstance(value, Mapping) or not value:
        return (path,) if path else ()
    return tuple(
        leaf for key in sorted(value) for leaf in leaves(value[key], (*path, key))
    )


def _changed_leaves(
    left: object, right: object, path: tuple[str, ...] = (), *, json_numbers: bool
) -> Iterator[tuple[str, ...]]:
    """Compare projections, naming the declared leaves of a table added or removed."""
    if left is MISSING or right is MISSING:
        yield from leaves(right if left is MISSING else left, path)
    elif isinstance(left, Mapping) and isinstance(right, Mapping):
        for key in typing.cast(set[str], left.keys() | right.keys()):
            yield from _changed_leaves(
                left.get(key, MISSING),
                right.get(key, MISSING),
                (*path, key),
                json_numbers=json_numbers,
            )
    elif not structured.same_structured_value(left, right, json_numbers=json_numbers):
        yield path


def different_paths(
    declared: Mapping[str, object], accepted: Mapping[str, object]
) -> tuple[KeyPath, ...]:
    """Compare two trees of fingerprints, naming affected keys."""
    return tuple(
        KeyPath(path)
        for path in sorted(_changed_leaves(declared, accepted, json_numbers=False))
    )


def changed_paths(
    kind: contract.ResourceKind,
    *,
    scopes: Iterable[Mapping[str, object]],
    before: Mapping[str, object],
    after: Mapping[str, object],
) -> tuple[KeyPath, ...]:
    """Name a change once, even when visible under both the old and new scopes."""
    paths: set[tuple[str, ...]] = set()
    for scope in scopes:
        paths.update(
            _changed_leaves(
                project(scope, before),
                project(scope, after),
                json_numbers=kind is contract.ResourceKind.JSON,
            )
        )
    return tuple(KeyPath(path) for path in sorted(paths))
