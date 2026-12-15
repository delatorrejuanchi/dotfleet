"""Terminal escaping, bounded diffs, structured paths, and English phrasing."""

import collections
import collections.abc
import difflib
import io
import json

from dotfleet import contract
from dotfleet.application import content_preview, outcomes
from dotfleet.contract import filesystem
from dotfleet.domain import (
    key_path,
    routing,
    selection,
    source,
    transition,
)

MAX_DIFF_BYTES = content_preview.MAX_PREVIEW_BYTES
MAX_DIFF_LINES = 200
MAX_SUMMARY_PATHS = 8
MAX_VALUE_CHARS = 160


def account_label(
    selector: selection.TargetSelector,
    route: routing.AccessRoute | None,
) -> str:
    """Lead with the selector the operator can pass to the next command."""
    access = f" [{route.kind}]" if route is not None else ""
    return f"{selector}{access}"


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    noun = singular if count == 1 else (plural_form or f"{singular}s")
    return f"{count} {noun}"


def human_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes / (1024 * 1024):.1f} MiB"


def blocked_conflicts(destination_count: int) -> str:
    return f"blocked (conflicts in {plural(destination_count, 'destination')})"


def operation_summary(
    operations: collections.abc.Sequence[outcomes.OperationRef],
) -> str:
    if not operations:
        return "no managed file changes"
    counts = collections.Counter(op.action for op in operations)
    parts = [
        f"{counts[action]} {action.value}"
        for action in (
            transition.FilesystemAction.CREATE,
            transition.FilesystemAction.UPDATE,
            transition.FilesystemAction.REMOVE,
        )
    ]
    if counts[transition.FilesystemAction.SET_MODE]:
        parts.append(f"{counts[transition.FilesystemAction.SET_MODE]} mode")
    summary = " ".join(parts)
    removed = sum(len(op.removed_paths) for op in operations)
    return f"{summary}, {plural(removed, 'key removal')}" if removed else summary


def terminal_text(value: object) -> str:
    """Keep printable text readable and escape terminal controls."""
    return "".join(
        character
        if character.isprintable()
        else json.dumps(character, ensure_ascii=True)[1:-1]
        for character in str(value)
    )


def terminal_diff_line(value: str) -> str:
    """Escape terminal controls in diff lines while preserving literal tabs."""
    escaped = value.replace("\\", "\\\\")
    return "".join(
        character
        if character.isprintable() or character == "\t"
        else json.dumps(character, ensure_ascii=True)[1:-1]
        for character in escaped
    )


def terminal_data(value: object) -> str:
    """Keep literal escape spellings distinct from encoded controls in data."""
    return terminal_text(str(value).replace("\\", "\\\\"))


def resource_label(kind: contract.ResourceKind) -> str:
    return {
        contract.ResourceKind.WHOLE_FILE: "whole file",
        contract.ResourceKind.SYMBOLIC_LINK: "symbolic link",
        contract.ResourceKind.JSON: "JSON",
        contract.ResourceKind.TOML: "TOML",
    }[kind]


def file_policy(policy: source.FilePolicy | None) -> str:
    if policy is None:
        return "symbolic link"
    kind = policy.resource_kind
    strategy = f"merge {resource_label(kind)}" if kind.is_document else "replace"
    mode = f"mode {policy.mode}"
    if policy.strategy_origin and policy.strategy_origin == policy.mode_origin:
        return f"{terminal_data(policy.strategy_origin)}: {strategy}, {mode}"
    if policy.strategy_origin:
        strategy += f" from {terminal_data(policy.strategy_origin)}"
    if policy.mode_origin:
        mode += f" from {terminal_data(policy.mode_origin)}"
    return f"{strategy}, {mode}"


def path_summary(paths: tuple[str, ...]) -> str:
    shown = ", ".join(terminal_data(path) for path in paths[:3])
    if len(paths) > 3:
        shown += f", ... ({len(paths)} total)"
    return shown


def structured_path(path: key_path.KeyPath) -> str:
    """Print a key pointer without interpreting controls or literal escape sequences."""
    encoded = terminal_data(path.to_pointer())
    if len(encoded) > MAX_VALUE_CHARS:
        return (
            encoded[:MAX_VALUE_CHARS]
            + f"... [path-sha256:{contract.Digest.of_bytes(encoded.encode())}]"
        )
    return encoded


def paths_summary(paths: tuple[key_path.KeyPath, ...]) -> str:
    visible = ", ".join(structured_path(path) for path in paths[:MAX_SUMMARY_PATHS])
    if len(paths) > MAX_SUMMARY_PATHS:
        visible += ", ... " + plural(len(paths) - MAX_SUMMARY_PATHS, "more path")
    return visible


def value_summary(value: content_preview.ValueView) -> str:
    match value:
        case content_preview.AbsentValue():
            return "absent"
        case content_preview.NonFileValue("missing"):
            return "absent (file missing)"
        case content_preview.NonFileValue(kind):
            return f"unavailable (installed object is {kind})"
        case content_preview.MappingPresent():
            return "mapping"
        case content_preview.OmittedValue(reason):
            return f"[path value omitted: {reason}]"
        case content_preview.ScalarValue(_, literal):
            encoded = terminal_text(literal)
            if len(encoded) > MAX_VALUE_CHARS:
                return encoded[:MAX_VALUE_CHARS] + (
                    f"... [truncated; "
                    f"value-sha256:{contract.Digest.of_bytes(encoded.encode())}]"
                )
            return encoded


def fact_summary(fact: content_preview.ContentFact, *, omit_file: bool = False) -> str:
    if fact.kind == "file":
        return (
            f"file {fact.byte_count} bytes sha256:{fact.digest}"
            if fact.byte_count is not None
            else "file (content omitted)"
            if omit_file
            else "file"
        )
    if fact.target is not None:
        return f"symbolic-link -> {terminal_data(fact.target)}"
    if fact.path_kind is not None:
        return f"unsupported {terminal_text(fact.path_kind)}"
    return fact.kind


def preview_lines(
    preview: content_preview.ContentPreview,
    *,
    reasons: collections.abc.Mapping[key_path.KeyPath, str] | None = None,
) -> list[str]:
    def path_header(path: key_path.KeyPath) -> str:
        header = f"    path {structured_path(path)}"
        reason = reasons.get(path) if reasons else None
        return f"{header} ({reason})" if reason else header

    match preview:
        case content_preview.NoContentPreview():
            return [path_header(path) for path in reasons or ()]
        case content_preview.ContentFactsView(facts):
            return [
                f"    {label}: {fact_summary(fact, omit_file=True)}"
                for label, fact in facts
            ]
        case content_preview.WholeFileDiffView(
            destination, old_content, new_content, old_label, new_label
        ):
            return unified_diff_lines(
                destination, old_content, new_content, old_label, new_label
            )
        case content_preview.OwnedKeyEffectsView(outcome, paths):
            if outcome is not content_preview.OwnedEffectsKind.VALUES:
                return [
                    *(path_header(path) for path in reasons or ()),
                    "    "
                    + {
                        content_preview.OwnedEffectsKind.NO_SEMANTIC_CHANGE: (
                            "no semantic owned-value change; document spelling may "
                            "change"
                        ),
                        content_preview.OwnedEffectsKind.ALREADY_MATCHES: (
                            "managed keys already match the source"
                        ),
                        content_preview.OwnedEffectsKind.NO_MANAGED_KEYS: (
                            "no managed keys to compare"
                        ),
                    }[outcome],
                ]
            lines: list[str] = []
            for owned_path in paths:
                lines.append(path_header(owned_path.path))
                facts = [
                    f"{fact.label}: {value_summary(fact.value)}"
                    for fact in owned_path.facts
                ]
                line = "      " + "    ".join(facts)
                if len(line) <= 80:
                    lines.append(line)
                else:
                    lines.extend("      " + item for item in facts)
            return lines


def unified_diff_lines(
    destination: filesystem.DestinationPath,
    old_content: bytes,
    content: bytes,
    old_label: str,
    new_label: str,
    *,
    indent: str = "    ",
) -> list[str]:
    if old_content == content:
        return []
    summary = (
        f"exact bytes: {len(old_content)} -> {len(content)}; "
        f"sha256:{contract.Digest.of_bytes(old_content)} -> "
        f"sha256:{contract.Digest.of_bytes(content)}"
    )
    if len(old_content) + len(content) > MAX_DIFF_BYTES:
        return [f"{indent}{terminal_data(destination)}: diff omitted; {summary}"]
    try:
        old_text, new_text = old_content.decode(), content.decode()
    except UnicodeDecodeError:
        return [f"{indent}{terminal_data(destination)}: binary content; {summary}"]
    # Preserve literal shell escapes in plain text. When controls require
    # escaping, also distinguish a literal escape from its displayed form.
    escape = not str(destination).isprintable() or any(
        not text.replace("\n", "").replace("\t", "").isprintable()
        for text in (old_text, new_text)
    )
    diff: list[str] = []
    if escape:
        diff.append("(control characters and backslashes escaped)")
    for line in difflib.unified_diff(
        io.StringIO(old_text).readlines(),
        io.StringIO(new_text).readlines(),
        fromfile=old_label + "/" + str(destination),
        tofile=new_label + "/" + str(destination),
    ):
        if len(diff) >= MAX_DIFF_LINES:
            diff.extend(("... diff truncated ...", summary))
            break
        value = line.removesuffix("\n")
        diff.append(terminal_diff_line(value) if escape else value)
        if not line.endswith("\n"):
            diff.append(r"\ No newline at end of file")
    return [f"{indent}{line}" for line in diff]


def content_summary(content: filesystem.ContentSnapshot | None) -> str:
    return fact_summary(content_preview.content_fact(content))
