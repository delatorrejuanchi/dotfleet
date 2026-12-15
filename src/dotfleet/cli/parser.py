"""Typed non-interactive CLI argument parser for Dotfleet."""

import argparse
import collections.abc
import dataclasses
import enum
import functools
import importlib.metadata
import pathlib
import sys
import typing
import uuid

from dotfleet import contract
from dotfleet.cli import terminal
from dotfleet.contract import filesystem
from dotfleet.domain import base, policy, routing, selection


class OutputFormat(enum.StrEnum):
    TEXT = "text"
    JSON = "json"


@dataclasses.dataclass(frozen=True, slots=True)
class PlanCommand:
    selection: selection.FleetSelection
    source_path: pathlib.Path | None
    commit: base.CommitSelector | None
    policy: policy.ResolutionPolicy
    output_format: OutputFormat


@dataclasses.dataclass(frozen=True, slots=True)
class DeployCommand:
    selection: selection.FleetSelection
    source_path: pathlib.Path | None
    commit: base.CommitSelector | None
    policy: policy.ResolutionPolicy
    output_format: OutputFormat


@dataclasses.dataclass(frozen=True, slots=True)
class DiffCommand:
    selection: selection.FleetSelection
    source_path: pathlib.Path | None
    commit: base.CommitSelector | None
    destinations: tuple[filesystem.DestinationPath, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class StatusCommand:
    selection: selection.FleetSelection
    source_path: pathlib.Path | None
    commit: base.CommitSelector | None
    output_format: OutputFormat
    explain: bool


@dataclasses.dataclass(frozen=True, slots=True)
class CheckCommand:
    source_path: pathlib.Path | None
    explain: bool


@dataclasses.dataclass(frozen=True, slots=True)
class TargetAddCommand:
    destination: routing.SshDestination
    name: selection.RemoteAlias | None
    expect_identity: contract.TargetIdentity | None
    python: str | None
    no_python: bool

    def __post_init__(self) -> None:
        if self.python is not None and self.no_python:
            raise ValueError("cannot combine --python and --no-python")
        routing.SshAccessRoute(self.destination, self.python)


@dataclasses.dataclass(frozen=True, slots=True)
class TargetListCommand:
    output_format: OutputFormat


@dataclasses.dataclass(frozen=True, slots=True)
class TargetShowCommand:
    selection: selection.FleetSelection
    output_format: OutputFormat


@dataclasses.dataclass(frozen=True, slots=True)
class TargetRenameCommand:
    target: selection.RemoteAlias
    new_name: selection.RemoteAlias


@dataclasses.dataclass(frozen=True, slots=True)
class TargetForgetCommand:
    target: selection.RemoteAlias


type ControllerCommand = (
    PlanCommand
    | DeployCommand
    | DiffCommand
    | StatusCommand
    | TargetAddCommand
    | TargetListCommand
    | TargetShowCommand
    | TargetRenameCommand
    | TargetForgetCommand
)

type Command = CheckCommand | ControllerCommand


def _package_version() -> str:
    try:
        return importlib.metadata.version("dotfleet")
    except importlib.metadata.PackageNotFoundError:
        return "unknown (not installed)"


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> typing.NoReturn:
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {terminal.terminal_text(message)}\n")


class _SelectOnce(argparse.Action):
    """A second source or account option must not silently replace a pin."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"specify {option_string} only once")
        setattr(namespace, self.dest, values)


def _add_target_args(
    parser: argparse.ArgumentParser,
    *,
    verb: str,
) -> None:
    parser.add_argument(
        "targets",
        nargs="*",
        metavar="TARGET",
        help=f"accounts to {verb} (default: self)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="select self and all saved remotes",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser_type = functools.partial(
        _ArgumentParser,
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser = parser_type(
        prog="dotfleet",
        description=(
            "Deploy dotfiles from Git to local and remote accounts.\n"
            "Use check to validate the working tree. Status, diff, plan and deploy\n"
            "inspect accounts against a commit (default: self and HEAD)."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {_package_version()}",
    )
    commands = parser.add_subparsers(
        dest="command", required=True, parser_class=parser_type
    )

    check = commands.add_parser(
        "check",
        help="Validate the working tree.",
        description=(
            "Validate the working tree, including untracked files Git doesn't ignore.\n"
            "Render for macOS and Linux without inspecting any accounts."
        ),
    )
    check.add_argument(
        "--explain",
        action="store_true",
        help="show exclusions, destinations, rules and permissions",
    )

    status = commands.add_parser(
        "status",
        help="Show which accounts need action and why.",
        description=(
            "Check whether the account needs changes or a decision.\n"
            "A kept difference can be clean. Use diff to see the values."
        ),
    )
    _add_target_args(status, verb="inspect")
    status.add_argument(
        "--commit",
        action=_SelectOnce,
        help="compare against this Git revision (default: HEAD)",
    )
    status.add_argument(
        "--explain",
        action="store_true",
        help="show committed paths, rules and changes since the last decision",
    )

    diff = commands.add_parser(
        "diff",
        help="Compare installed files and keys with the source.",
        description=(
            "Compare installed values with the source after rendering templates.\n"
            "This includes differences you chose to keep. Use plan to preview writes."
        ),
    )
    _add_target_args(diff, verb="diff")
    diff.add_argument(
        "--path",
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "compare this exact path relative to the account's home, "
            "using ## for a literal # (repeatable)"
        ),
    )
    diff.add_argument(
        "--commit",
        action=_SelectOnce,
        help="compare against this Git revision (default: HEAD)",
    )

    deploy_options = _ArgumentParser(add_help=False)
    _add_target_args(deploy_options, verb="operate on")
    deploy_options.add_argument(
        "--commit",
        action=_SelectOnce,
        help="use this Git revision even with uncommitted edits (default: clean HEAD)",
    )
    deploy_options.add_argument(
        "--expect-identity",
        action=_SelectOnce,
        metavar="UUID",
        help="require a single remote registered with this account UUID",
    )
    deploy_options.add_argument(
        "--use-source",
        action="append",
        default=[],
        metavar="PATH[#/KEY]",
        help="choose the source value or remove an item it dropped (repeatable)",
    )
    deploy_options.add_argument(
        "--keep-installed",
        action="append",
        default=[],
        metavar="PATH[#/KEY]",
        help="choose the installed value, even if the item is missing (repeatable)",
    )

    choices = (
        "\nMake choices for one account at a time. Use PATH for a whole file,\n"
        "link or missing merged document. Use PATH#/KEY for a single key.\n"
        "For whole files, each choice covers contents and permissions.\n"
        "You can also choose a side when there is no conflict.\n"
        "In filenames, write ## for # and use ./ before a leading dash.\n"
        "In keys, replace ~ with ~0 and / with ~1.\n"
        "If the source drops a merged document, --keep-installed PATH leaves\n"
        "the entire path untouched, even if the document no longer parses.\n"
        "\nDeploy can overwrite local edits, including changes made since the\n"
        "preview. A commit ID pins only the Git input."
    )
    plan = commands.add_parser(
        "plan",
        parents=[deploy_options],
        help="Preview decisions and file changes for a commit.",
        description=(
            "Preview a commit without saving the plan or changing files.\n"
            "Copy a suggested command to preview one choice or several at once.\n"
            "To apply, replace plan with deploy in the reviewed command.\n"
        )
        + choices,
    )
    deploy = commands.add_parser(
        "deploy",
        parents=[deploy_options],
        help="Inspect again and apply the chosen changes per account.",
        description="Inspect again using the options you reviewed with dotfleet plan.\n"
        "A blocked account does not prevent deployment to other accounts.\n" + choices,
    )

    target = commands.add_parser(
        "target",
        help="Inspect accounts and manage this controller's SSH routes.",
        description=(
            "Inspect accounts and manage SSH routes on this controller.\n"
            "Use self for the local account and saved names for remotes."
        ),
    )
    target_commands = target.add_subparsers(
        dest="target_command", required=True, parser_class=parser_type
    )
    add = target_commands.add_parser(
        "add",
        help="Attach a remote account over OpenSSH to this controller.",
        description=(
            "Connect over SSH and save the verified route on this controller.\n"
            "A new route initializes the remote identity if needed. Refreshing a\n"
            "saved route requires the same account identity."
        ),
    )
    add.add_argument(
        "destination",
        metavar="DEST",
        help="SSH destination (alias from ~/.ssh/config, host or user@host)",
    )
    add.add_argument(
        "--name",
        action=_SelectOnce,
        metavar="NAME",
        help=(
            "remote alias on this controller "
            "(defaults to DEST when it is a plain alias)"
        ),
    )
    add.add_argument(
        "--expect-identity",
        action=_SelectOnce,
        metavar="UUID",
        help="require the remote account to already have this exact identity UUID",
    )
    py_group = add.add_mutually_exclusive_group()
    py_group.add_argument(
        "--python",
        action=_SelectOnce,
        metavar="PATH",
        help="absolute remote Python executable (default: saved path or python3)",
    )
    py_group.add_argument(
        "--no-python",
        action="store_true",
        help="clear a previously saved --python override",
    )
    target_list = target_commands.add_parser(
        "list",
        help="List self and this controller's saved remote routes.",
        description=(
            "Show saved routes without connecting.\n"
            "Use dotfleet target show to inspect accounts."
        ),
    )
    show = target_commands.add_parser(
        "show",
        help="Inspect account identities and accepted sources.",
        description=(
            "Inspect each account's identity, system information and accepted sources."
        ),
    )
    _add_target_args(show, verb="inspect")
    rename = target_commands.add_parser(
        "rename",
        help="Rename a saved remote on this controller.",
        description="Change a saved alias without connecting to the remote account.",
    )
    rename.add_argument("target", metavar="NAME", help="saved remote alias")
    rename.add_argument(
        "new_name", metavar="NEW_NAME", help="new alias on this controller"
    )
    forget = target_commands.add_parser(
        "forget",
        help="Remove this controller's route to a remote account.",
        description=(
            "Remove the saved route from this controller.\n"
            "The remote files and history stay in place."
        ),
    )
    forget.add_argument("target", metavar="TARGET", help="saved remote name to forget")

    for subcommand in (status, plan, deploy, target_list, show):
        subcommand.add_argument(
            "--format",
            choices=[item.value for item in OutputFormat],
            default=OutputFormat.TEXT.value,
            help="select human-readable or machine-readable output",
        )
    for subcommand in (plan, deploy, diff, status, check):
        subcommand.add_argument(
            "--source",
            action=_SelectOnce,
            metavar="PATH",
            help="use this source checkout (default: the enclosing checkout)",
        )

    return parser


def _parse_selection(parsed: argparse.Namespace) -> selection.FleetSelection:
    if parsed.all and parsed.targets:
        raise ValueError("cannot combine --all with explicit target names")
    if parsed.all:
        return selection.ALL_TARGETS
    if "all" in parsed.targets:
        raise ValueError("all is reserved for fleet-wide selection; pass --all")
    if parsed.targets:
        selectors = tuple(
            selection.parse_target_selector(raw) for raw in parsed.targets
        )
        return selection.ExplicitTargets(selectors)
    return selection.DEFAULT_SELECTION


def _parse_source_path(raw: str | None) -> pathlib.Path | None:
    if raw == "":
        raise ValueError("--source requires a nonempty path")
    return None if raw is None else pathlib.Path(raw)


def _parse_commit(raw: str | None) -> base.CommitSelector | None:
    return None if raw is None else base.CommitSelector(raw)


def _parse_expected_identity(raw: str | None) -> contract.TargetIdentity | None:
    if raw is None:
        return None
    try:
        return contract.TargetIdentity(uuid.UUID(raw))
    except ValueError as error:
        raise ValueError("--expect-identity requires a UUID") from error


def parse_command(
    arguments: collections.abc.Sequence[str] | None = None,
) -> Command:
    """Parse CLI arguments once into a validated Command value."""
    parsed = _build_parser().parse_args(arguments)
    match parsed.command:
        case "plan" | "deploy":
            command = PlanCommand if parsed.command == "plan" else DeployCommand
            accounts = _parse_selection(parsed)
            if identity := _parse_expected_identity(parsed.expect_identity):
                match accounts:
                    case selection.ExplicitTargets((selection.NamedTarget(name),)):
                        accounts = selection.ExplicitTargets(
                            (selection.NamedTarget(name, identity),)
                        )
                    case _:
                        raise ValueError("--expect-identity requires a single remote")
            if (parsed.use_source or parsed.keep_installed) and (
                isinstance(accounts, selection.AllTargets)
                or len(accounts.selectors) > 1
            ):
                raise ValueError(
                    "--use-source and --keep-installed require a single account. "
                    "Preview each account separately"
                )
            return command(
                selection=accounts,
                source_path=_parse_source_path(parsed.source),
                commit=_parse_commit(parsed.commit),
                policy=policy.ResolutionPolicy.parse(
                    use_source=tuple(parsed.use_source),
                    keep_installed=tuple(parsed.keep_installed),
                ),
                output_format=OutputFormat(parsed.format),
            )
        case "diff":
            return DiffCommand(
                selection=_parse_selection(parsed),
                source_path=_parse_source_path(parsed.source),
                commit=_parse_commit(parsed.commit),
                destinations=tuple(
                    policy.parse_destination(raw) for raw in parsed.path
                ),
            )
        case "status":
            return StatusCommand(
                selection=_parse_selection(parsed),
                source_path=_parse_source_path(parsed.source),
                commit=_parse_commit(parsed.commit),
                output_format=OutputFormat(parsed.format),
                explain=bool(parsed.explain),
            )
        case "check":
            return CheckCommand(
                source_path=_parse_source_path(parsed.source),
                explain=bool(parsed.explain),
            )
        case "target":
            match parsed.target_command:
                case "add":
                    return TargetAddCommand(
                        destination=routing.SshDestination(parsed.destination),
                        name=(
                            selection.RemoteAlias(parsed.name)
                            if parsed.name is not None
                            else None
                        ),
                        expect_identity=_parse_expected_identity(
                            parsed.expect_identity
                        ),
                        python=parsed.python,
                        no_python=bool(parsed.no_python),
                    )
                case "list":
                    return TargetListCommand(
                        output_format=OutputFormat(parsed.format),
                    )
                case "show":
                    return TargetShowCommand(
                        selection=_parse_selection(parsed),
                        output_format=OutputFormat(parsed.format),
                    )
                case "rename":
                    return TargetRenameCommand(
                        target=selection.RemoteAlias(parsed.target),
                        new_name=selection.RemoteAlias(parsed.new_name),
                    )
                case "forget":
                    if parsed.target == "self":
                        raise ValueError(
                            "self is always available and cannot be forgotten"
                        )
                    return TargetForgetCommand(
                        target=selection.RemoteAlias(parsed.target)
                    )
                case _:
                    raise AssertionError("argparse returned an unknown target command")
        case _:
            raise AssertionError("argparse returned an unknown command")
