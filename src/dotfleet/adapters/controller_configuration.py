"""Private controller SSH address book (schema_version = 1, stdlib + tomlkit).

`remotes.toml` lives in the controller account's state root and follows the
target runtime's private-state rules: an owner-only directory and file, atomic
replacement, and the same state-root lock that serializes account writers.
"""

import collections.abc
import contextlib
import dataclasses
import pathlib
import tomllib

import tomlkit

from dotfleet import contract
from dotfleet.domain import failure, routing, selection
from dotfleet.target_runtime import account, errors, files


def _route_book_exists(path: pathlib.Path) -> bool:
    """A missing file in a real directory is an empty route book, even if shared.

    Never search through a link in place of the private root. An existing
    route book requires an owner-only directory.
    """
    try:
        if path.parent.is_dir(follow_symlinks=False):
            path.lstat()
        files.require_private_dir(path.parent)
    except FileNotFoundError:
        return False
    return True


def parse_remotes_document(content: str) -> tuple[routing.RemoteTarget, ...]:
    try:
        data = tomllib.loads(content)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"remotes.toml: {error}") from error
    obj = contract.require_object(
        data, "remotes.toml", required={"schema_version"}, optional={"target"}
    )
    contract.require_schema_version_1(obj, "remotes.toml")
    items = contract.require_list(obj.get("target", []), "target")
    definitions: list[routing.RemoteTarget] = []
    for index, raw in enumerate(items):
        where = f"target[{index}]"
        entry = contract.require_object(
            raw,
            where,
            required={"alias", "target_identity", "destination"},
            optional={"python"},
        )
        alias = selection.RemoteAlias.parse(entry["alias"], f"{where}.alias")
        identity = contract.TargetIdentity.parse(
            entry["target_identity"], f"{where}.target_identity"
        )
        destination = routing.SshDestination(
            contract.require_str(entry["destination"], f"{where}.destination")
        )
        python = contract.require_optional_str(entry.get("python"), f"{where}.python")
        definitions.append(
            routing.RemoteTarget(
                alias, identity, routing.SshAccessRoute(destination, python)
            )
        )
    if len({d.alias for d in definitions}) != len(definitions):
        raise ValueError("controller target names must be unique")
    if len({d.target_identity for d in definitions}) != len(definitions):
        raise ValueError("controller target identities must be unique")
    destinations = {d.access_route.destination for d in definitions}
    if len(destinations) != len(definitions):
        raise ValueError("controller SSH destinations must be unique")
    return tuple(definitions)


def dump_remotes_document(
    definitions: collections.abc.Iterable[routing.RemoteTarget],
) -> bytes:
    entries: list[dict[str, object]] = []
    for definition in sorted(definitions, key=lambda d: str(d.alias)):
        route = definition.access_route
        entry: dict[str, object] = {
            "alias": str(definition.alias),
            "target_identity": str(definition.target_identity),
            "destination": str(route.destination),
        }
        if route.python is not None:
            entry["python"] = route.python
        entries.append(entry)
    payload: dict[str, object] = {"schema_version": 1}
    if entries:
        payload["target"] = entries
    return tomlkit.dumps(payload).encode("utf-8")


class ControllerConfigurationStore:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path

    def _read(self) -> tuple[routing.RemoteTarget, ...]:
        try:
            if not _route_book_exists(self.path):
                return ()
            content = files.read_private_bytes(self.path)
        except FileNotFoundError:
            return ()
        except OSError as error:
            raise ValueError(f"cannot read {self.path}: {error.strerror}") from error
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(f"remotes.toml: {error}") from error
        return parse_remotes_document(text)

    def remotes(self) -> dict[selection.RemoteAlias, routing.RemoteTarget]:
        return {d.alias: d for d in self._read()}

    def save_verified(
        self,
        definition: routing.RemoteTarget,
        *,
        previous: routing.RemoteTarget | None,
    ) -> routing.Registration:
        with self._locked_directory():
            current = list(self._read())
            saved = next(
                (d for d in current if d.target_identity == definition.target_identity),
                None,
            )
            if saved == definition:
                return routing.Registration.UNCHANGED
            if saved != previous:
                raise ValueError(f"registration for {definition.alias} changed; retry")
            remaining = [
                d for d in current if d.target_identity != definition.target_identity
            ]
            if any(d.alias == definition.alias for d in remaining):
                raise ValueError(
                    f"target name {str(definition.alias)!r} is already used "
                    "by another account"
                )
            if any(
                d.access_route.destination == definition.access_route.destination
                for d in remaining
            ):
                raise ValueError(
                    f"SSH destination {str(definition.access_route.destination)!r} "
                    "is already used by another account"
                )
            remaining.append(definition)
            self._write(remaining)
            return (
                routing.Registration.ADDED
                if saved is None
                else routing.Registration.REFRESHED
            )

    def rename(
        self, name: selection.RemoteAlias, new_name: selection.RemoteAlias
    ) -> None:
        with self._edit_route(name) as (entry, remaining):
            if name != new_name:
                if new_name in remaining:
                    raise ValueError(f"remote alias {new_name} is already in use")
                remaining[new_name] = dataclasses.replace(entry, alias=new_name)
                self._write(remaining.values())

    def forget(self, name: selection.RemoteAlias) -> routing.SshAccessRoute:
        with self._edit_route(name) as (entry, remaining):
            self._write(remaining.values())
            return entry.access_route

    @contextlib.contextmanager
    def _edit_route(
        self, name: selection.RemoteAlias
    ) -> collections.abc.Generator[
        tuple[routing.RemoteTarget, dict[selection.RemoteAlias, routing.RemoteTarget]]
    ]:
        if not _route_book_exists(self.path):
            raise failure.UnknownRemoteError(name)
        with self._locked_directory():
            remaining = self.remotes()
            if name not in remaining:
                raise failure.UnknownRemoteError(name)
            entry = remaining.pop(name)
            yield entry, remaining

    @contextlib.contextmanager
    def _locked_directory(self) -> collections.abc.Generator[pathlib.Path]:
        directory = self.path.parent
        try:
            files.ensure_private_dir(directory)
            with account.state_root_lock(directory):
                yield directory
        except errors.ProtocolError as error:
            raise ValueError(str(error)) from error
        except errors.TargetBusyError as error:
            raise failure.TargetBusy(str(error)) from error

    def _write(
        self, definitions: collections.abc.Iterable[routing.RemoteTarget]
    ) -> None:
        content = dump_remotes_document(definitions)
        files.atomic_write_bytes(self.path.parent, self.path.name, content)
