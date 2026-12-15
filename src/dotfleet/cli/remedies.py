"""Shell-quoted copy-pasteable commands and actionable error formatting."""

import collections.abc
import os
import pathlib
import shlex
import subprocess
import typing

from dotfleet.application import compile_source, outcomes
from dotfleet.cli import terminal
from dotfleet.domain import (
    base,
    failure,
    policy,
    routing,
    selection,
)


def _shell_word(value: str) -> str:
    if value.isprintable():
        return shlex.quote(value)
    return "$'" + "".join(f"\\{byte:03o}" for byte in os.fsencode(value)) + "'"


def shell_command(arguments: collections.abc.Iterable[str]) -> str:
    words = tuple(arguments)
    if all(word.isprintable() for word in words):
        return shlex.join(words)
    return " ".join(_shell_word(word) for word in words)


def _choice_flag(side: policy.ContentChoice) -> str:
    return "--use-source" if side is policy.ContentChoice.SOURCE else "--keep-installed"


def choice_option(rule: policy.ChoiceRule) -> str:
    return shell_command((_choice_flag(rule.choice), rule.spec))


def _retry_registration(remote: routing.RemoteTarget) -> str:
    route = remote.access_route
    args = [
        "dotfleet",
        "target",
        "add",
        str(route.destination),
        "--name",
        str(remote.alias),
        "--expect-identity",
        str(remote.target_identity),
    ]
    if route.python is not None:
        args.extend(("--python", route.python))
    else:
        args.append("--no-python")
    return shell_command(args)


def inspection_command(
    subcommand: typing.Literal["plan", "status", "diff"],
    selector: selection.TargetSelector,
    commit_oid: base.CommitOid,
    *,
    source_path: pathlib.Path | None = None,
    choices: collections.abc.Iterable[policy.ChoiceRule] = (),
) -> str:
    args = ["dotfleet", subcommand, str(selector)]
    if source_path is not None:
        args.extend(("--source", str(source_path)))
    args.extend(("--commit", str(commit_oid)))
    if (
        subcommand == "plan"
        and isinstance(selector, selection.NamedTarget)
        and selector.expected_identity is not None
    ):
        args.extend(("--expect-identity", str(selector.expected_identity)))
    for rule in choices:
        args.extend((_choice_flag(rule.choice), rule.spec))
    return shell_command(args)


def blocked_target_remedy(blocked: outcomes.BlockedTarget) -> str | None:
    if blocked.host_key_destination is not None:
        cmd = shell_command(("ssh", str(blocked.host_key_destination), "true"))
        return f"verify the host key first with: {cmd}"
    return None


def format_error(error: BaseException) -> str:
    """Translate structured domain/application errors into actionable CLI messages."""
    match error:
        case outcomes.RemoteSyncError():
            return f"{error}. Retry with: {_retry_registration(error.remote)}"
        case failure.HostKeyVerificationError():
            cmd = shell_command(("ssh", str(error.destination), "true"))
            return f"{error.detail}; verify the host key first with: {cmd}"
        case failure.UnknownRemoteError():
            return (
                f"unknown remote {error.alias}; list saved remotes with "
                "dotfleet target list or register one with dotfleet target add DEST"
            )
        case outcomes.RemoteNeedsNameError():
            return f"{error}. Add --name NAME to your command"
        case outcomes.UnmatchedDestinationError():
            message = (
                f"--path {policy.format_key_spec(error.destination)!r} matched "
                "no destination on the inspected accounts"
            )
            if error.unprepared:
                blocked = ", ".join(
                    f"{target.selector} ({target.reason.value})"
                    for target in error.unprepared
                )
                message += (
                    f". Could not prepare {blocked}. Resolve the block and retry "
                    "or run separate commands for each account"
                )
            return message
        case failure.DirtyWorktreeError():
            return (
                f"{error} (dirty: {terminal.path_summary(error.dirty_paths)}); "
                "commit your changes or pass --commit HEAD"
            )
        case subprocess.CalledProcessError():
            detail = error.stderr
            if isinstance(detail, bytes):
                detail = detail.decode(errors="replace")
            return f"{error}: {detail.strip()}" if detail else str(error)
        case compile_source.SourceCheckoutError():
            return f"{error}. To use a different checkout, pass --source PATH"
        case _:
            return str(error)
