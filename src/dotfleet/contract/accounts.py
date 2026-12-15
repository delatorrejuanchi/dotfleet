"""Account identity, enrollment, operating system and storage locations."""

from __future__ import annotations

import collections.abc
import dataclasses
import os
import pathlib
import platform
import pwd
import typing

from dotfleet import contract


class OperatingSystem(contract.RecordEnum):
    DARWIN = "darwin"
    LINUX = "linux"


@dataclasses.dataclass(frozen=True, slots=True)
class TargetEnrollment:
    """A source's binding to one account."""

    source_id: contract.SourceId
    target_identity: contract.TargetIdentity

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        obj = contract.require_object(
            raw,
            where,
            required={"schema_version", "source_id", "target_identity"},
        )
        contract.require_schema_version_1(obj, where)
        prefix = f"{where}." if where else ""
        return cls(
            contract.SourceId.parse(obj["source_id"], f"{prefix}source_id"),
            contract.TargetIdentity.parse(
                obj["target_identity"], f"{prefix}target_identity"
            ),
        )

    def to_json(self) -> contract.JsonObject:
        return {
            "schema_version": contract.SCHEMA_VERSION,
            "source_id": str(self.source_id),
            "target_identity": str(self.target_identity),
        }

    def require_registration(self, raw: object, where: str) -> None:
        expected = self.to_json()
        record = contract.require_object(raw, where, required=expected.keys())
        contract.require_schema_version_1(record, where)
        if record != expected:
            raise contract.record_error(
                where,
                f"must belong to source {self.source_id.value!r} in account "
                f"{self.target_identity}",
            )


def parse_source_ids(raw: object, where: str) -> tuple[contract.SourceId, ...]:
    sources = [
        contract.SourceId.parse(item, f"{where}[{index}]")
        for index, item in enumerate(contract.require_list(raw, where))
    ]
    if len(set(sources)) != len(sources):
        raise contract.record_error(where, "source ids must be unique")
    return tuple(sorted(sources, key=str))


def passwd_home() -> pathlib.Path:
    """Resolve the effective user's home directory from the system passwd database."""
    return pathlib.Path(pwd.getpwuid(os.geteuid()).pw_dir)


def state_root_for_home(
    home: pathlib.Path, *, system: str | None = None
) -> pathlib.Path:
    """Deterministic per-platform state root under an account home."""
    system_name = platform.system().lower() if system is None else system.lower()
    if system_name == "darwin":
        return home / "Library" / "Application Support" / "dotfleet"
    return home / ".local" / "state" / "dotfleet"


@dataclasses.dataclass(frozen=True, slots=True)
class AccountLocation:
    """Keep the path used to reach home as well as its resolved directory."""

    home: pathlib.Path
    state_root: pathlib.Path
    home_access: pathlib.Path = dataclasses.field(init=False)

    def __post_init__(self) -> None:
        if not self.home.is_absolute():
            raise ValueError(f"account home must be an absolute path: {self.home}")
        if not self.state_root.is_absolute():
            raise ValueError(
                f"account state_root must be an absolute path: {self.state_root}"
            )

        access = self.home
        resolved = access.resolve()
        object.__setattr__(self, "home_access", access)
        object.__setattr__(self, "home", resolved)
        if self.state_root.is_relative_to(access):
            root = resolved / self.state_root.relative_to(access)
            object.__setattr__(self, "state_root", root)

    @property
    def remotes_path(self) -> pathlib.Path:
        """Controller SSH route book, co-located inside state_root."""
        return self.state_root / "remotes.toml"

    @classmethod
    def from_home(cls, home: pathlib.Path, *, system: str | None = None) -> typing.Self:
        access = home.expanduser().absolute()
        return cls(access, state_root_for_home(access, system=system))

    @classmethod
    def from_passwd(cls, *, system: str | None = None) -> typing.Self:
        """Resolve location from system passwd (clean-env SSH bootstrap)."""
        return cls.from_home(passwd_home(), system=system)

    @classmethod
    def resolve_local(
        cls,
        env: collections.abc.Mapping[str, str] | None = None,
        *,
        system: str | None = None,
    ) -> typing.Self:
        """Resolve local CLI account location; fail closed on invalid explicit HOME."""
        mapping = os.environ if env is None else env
        if "HOME" in mapping:
            raw = mapping["HOME"]
            if not raw or "\x00" in raw:
                raise ValueError(
                    "HOME is set but empty or invalid; unset HOME or point it at "
                    "an existing absolute directory"
                )
            candidate = pathlib.Path(raw)
            if not candidate.is_absolute():
                raise ValueError(f"HOME must be an absolute path: {raw!r}")
            try:
                stat_result = candidate.stat()
            except OSError as error:
                raise ValueError(
                    f"HOME does not refer to an accessible directory: {raw!r}"
                ) from error
            if not candidate.is_dir():
                raise ValueError(
                    f"HOME does not refer to an existing directory: {raw!r}"
                )
            if stat_result.st_uid != os.geteuid():
                raise ValueError(
                    f"HOME directory {raw!r} is not owned by the current user"
                )
            return cls.from_home(candidate, system=system)
        return cls.from_passwd(system=system)
