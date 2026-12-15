"""Resolve the source layout once, then render its files for each operating system."""

import dataclasses
import pathlib
import re

import jinja2
import jinja2.nodes
import jinja2.sandbox

from dotfleet import contract
from dotfleet.adapters import git, source_configuration
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import base, failure, routing, source, structured

_TEMPLATE_SUFFIX = "##template"
_SOURCE_CONFIGURATION_PATH = ".dotfleet/source.toml"
type SourceRepository = git.GitRepository
_HEAD_COMMIT_SELECTOR = base.CommitSelector("HEAD")
_TEMPLATE_NODES = (
    jinja2.nodes.Template,
    jinja2.nodes.TemplateData,
    jinja2.nodes.Output,
    jinja2.nodes.Name,
    jinja2.nodes.Const,
    jinja2.nodes.List,
    jinja2.nodes.Tuple,
    jinja2.nodes.If,
    jinja2.nodes.Compare,
    jinja2.nodes.Operand,
    jinja2.nodes.And,
    jinja2.nodes.Or,
    jinja2.nodes.Not,
)


@dataclasses.dataclass(frozen=True, slots=True, init=False)
class CommittedSource:
    commit_oid: base.CommitOid
    layout: SourceLayout

    def __init__(self, tree: git.CommittedGitTree) -> None:
        if not isinstance(tree, git.CommittedGitTree):
            raise ValueError("a committed source requires a committed Git tree")
        object.__setattr__(self, "commit_oid", tree.commit_oid)
        object.__setattr__(self, "layout", _layout(tree))

    @property
    def source_revision(self) -> source.SourceRevision:
        return source.SourceRevision(
            self.layout.configuration.source_id, self.commit_oid
        )


@dataclasses.dataclass(frozen=True, slots=True)
class WorktreeSource:
    """Diagnostic-only source that cannot carry a deployment revision."""

    layout: SourceLayout


type ParsedSource = CommittedSource | WorktreeSource


@dataclasses.dataclass(frozen=True, slots=True)
class SelectedSource:
    source_path: str
    destination: filesystem.DestinationPath
    policy: source.FilePolicy | None  # Symbolic links have no file policy.


@dataclasses.dataclass(frozen=True, slots=True)
class _SourceFile:
    selected: SelectedSource
    content: bytes


@dataclasses.dataclass(frozen=True, slots=True)
class SkippedSource:
    source_path: str
    reason: str


@dataclasses.dataclass(frozen=True, slots=True)
class SourceLayout:
    """Only file contents can depend on the operating system."""

    configuration: source_configuration.SourceConfiguration
    files: tuple[_SourceFile, ...]
    skipped: tuple[SkippedSource, ...]

    def __post_init__(self) -> None:
        source.require_disjoint_destinations(self.destinations)

    @property
    def destinations(self) -> tuple[filesystem.DestinationPath, ...]:
        return tuple(file.selected.destination for file in self.files)

    @property
    def selected(self) -> dict[filesystem.DestinationPath, SelectedSource]:
        return {file.selected.destination: file.selected for file in self.files}

    @property
    def explanations(self) -> tuple[SelectedSource | SkippedSource, ...]:
        entries = (*self.skipped, *(file.selected for file in self.files))
        return tuple(sorted(entries, key=lambda entry: entry.source_path))


class SourceCheckoutError(ValueError):
    """The selected checkout cannot supply a Dotfleet source."""


def open_repository(
    path: pathlib.Path | None = None, *, cwd: pathlib.Path | None = None
) -> git.GitRepository:
    if path is not None:
        return git.GitRepository(path.expanduser())
    try:
        return git.GitRepository.enclosing_source(
            pathlib.Path.cwd() if cwd is None else cwd
        )
    except ValueError as error:
        raise SourceCheckoutError(str(error)) from error


def _selected_tree(
    repository: git.GitRepository, commit_selector: base.CommitSelector | base.CommitOid
) -> git.CommittedGitTree:
    tree = repository.read_tree(commit_selector)
    manifest = tree.files.get(_SOURCE_CONFIGURATION_PATH)
    if manifest is None or manifest.mode is git.GitBlobMode.SYMBOLIC_LINK:
        raise SourceCheckoutError(
            f"source checkout requires a regular {_SOURCE_CONFIGURATION_PATH} "
            "in the selected commit"
        )
    return tree


def read_committed_source(
    repository: git.GitRepository,
    commit_selector: base.CommitSelector = _HEAD_COMMIT_SELECTOR,
) -> CommittedSource:
    return CommittedSource(_selected_tree(repository, commit_selector))


def _checkout(
    repository: git.GitRepository,
    revision: base.CommitSelector | None = None,
    *,
    include_untracked: bool = False,
) -> tuple[git.CommittedGitTree, git.WorktreeStatus]:
    worktree = repository.worktree_status(include_untracked=include_untracked)
    selected = revision or worktree.head
    if selected is None:
        raise SourceCheckoutError(
            f"no committed source at HEAD. First commit {_SOURCE_CONFIGURATION_PATH} "
            "and your dotfiles"
        )
    return _selected_tree(repository, selected), worktree


def read_inspection_source(
    repository: git.GitRepository,
    revision: base.CommitSelector | None = None,
) -> tuple[CommittedSource, git.WorktreeStatus]:
    """Compare a commit and report tracked edits, including staged changes."""
    tree, worktree = _checkout(repository, revision)
    return CommittedSource(tree), worktree


def read_deployment_source(
    repository: git.GitRepository,
    revision: base.CommitSelector | None = None,
) -> tuple[CommittedSource, tuple[str, ...]]:
    """A pinned commit, or a clean HEAD with warnings about untracked paths."""
    if revision is not None:
        return read_committed_source(repository, revision), ()
    tree, worktree = _checkout(repository, include_untracked=True)
    if worktree.tracked_edits:
        raise failure.DirtyWorktreeError(worktree.tracked_edits)
    committed = CommittedSource(tree)
    return committed, tuple(
        path
        for path in worktree.untracked
        if _source_exclusion(path, committed.layout.configuration.exclude) is None
    )


def read_worktree_source(repository: git.GitRepository) -> WorktreeSource:
    return WorktreeSource(_layout(repository.read_worktree()))


def _read_configuration(
    tree: git.CommittedGitTree | git.Worktree,
) -> source_configuration.SourceConfiguration:
    manifest = _SOURCE_CONFIGURATION_PATH
    blobs = tree.read_blobs((manifest,)) if manifest in tree.files else ()
    if not blobs or blobs[0].mode is git.GitBlobMode.SYMBOLIC_LINK:
        raise SourceCheckoutError(
            f"source checkout requires a regular {_SOURCE_CONFIGURATION_PATH} "
            "in the working tree"
        )
    try:
        return source_configuration.parse_source_configuration(blobs[0].content)
    except ValueError as error:
        raise ValueError(f"invalid {_SOURCE_CONFIGURATION_PATH}: {error}") from error


def _layout(tree: git.CommittedGitTree | git.Worktree) -> SourceLayout:
    config = _read_configuration(tree)
    selected: list[str] = []
    skipped: list[SkippedSource] = []
    for path in (*tree.files, *tree.submodules):
        if path == _SOURCE_CONFIGURATION_PATH:
            continue
        if path == ".dotfleet" or path.startswith(".dotfleet/"):
            raise ValueError(f"unknown reserved source path: {path}")
        if path in tree.submodules:
            excluded = _excluded_by(path, config.exclude)
            if excluded is None:
                raise ValueError(
                    f"cannot deploy Git submodule {path!r}; "
                    "exclude its path in the manifest"
                )
        else:
            excluded = _source_exclusion(path, config.exclude)
        if excluded is not None:
            skipped.append(SkippedSource(path, f"excluded by {excluded}"))
            continue
        selected.append(path)

    files: list[_SourceFile] = []
    unmatched = set(config.rules)
    for blob in tree.read_blobs(tuple(selected)):
        try:
            entry = _select_source(blob, config, unmatched)
            files.append(_SourceFile(entry, blob.content))
        except ValueError as error:
            raise ValueError(f"{blob.path}: {error}") from error
    if unmatched:
        paths_text = ", ".join(map(repr, sorted(unmatched)))
        raise ValueError(f"rule paths match no included regular file: {paths_text}")
    files.sort(key=lambda file: file.selected.destination)
    return SourceLayout(config, tuple(files), tuple(skipped))


def _select_source(
    blob: git.GitBlob,
    config: source_configuration.SourceConfiguration,
    unmatched: set[str],
) -> SelectedSource:
    name = blob.path.removesuffix(_TEMPLATE_SUFFIX)
    template = name != blob.path
    if "##" in name:
        if "/" in name.partition("##")[2]:
            raise ValueError("source modifiers belong on the filename")
        raise ValueError("unknown source modifier: expected ##template")
    if filesystem.path_collision_key(name.partition("/")[0]) == ".dotfleet":
        raise ValueError("source destination uses the control namespace")
    destination = filesystem.DestinationPath(name)
    if blob.mode is git.GitBlobMode.SYMBOLIC_LINK:
        if template:
            raise ValueError("a symbolic link cannot be templated")
        if name in config.rules:
            raise ValueError("a rule cannot target a symbolic link")
        return SelectedSource(blob.path, destination, None)

    declarations: list[tuple[str, source.FileRule]] = []
    if config.defaults is not None:
        declarations.append(("[defaults]", config.defaults))
    for path in (*(f"{parent}/" for parent in destination.parents), name):
        if rule := config.rules.get(path):
            unmatched.discard(path)
            declarations.append((f"rule {path}", rule))
    policy = source.FilePolicy.resolve(
        destination, declarations, executable=blob.mode is git.GitBlobMode.EXECUTABLE
    )
    return SelectedSource(blob.path, destination, policy)


def _excluded_by(
    path: str, patterns: tuple[source.RelativeGlob, ...]
) -> source.RelativeGlob | None:
    return next((pattern for pattern in patterns if pattern.excludes(path)), None)


def _source_exclusion(
    path: str, patterns: tuple[source.RelativeGlob, ...]
) -> source.RelativeGlob | None:
    direct = _excluded_by(path, patterns)
    if direct is not None or not path.endswith(_TEMPLATE_SUFFIX):
        return direct
    return _excluded_by(path.removesuffix(_TEMPLATE_SUFFIX), patterns)


def _render_template(
    content: bytes, operating_system: accounts.OperatingSystem, source_path: str
) -> bytes:
    variables = {"operating_system": operating_system.value}
    newline_sequences = set(re.findall(rb"\r\n|\r|\n", content))
    if len(newline_sequences) > 1:
        raise ValueError(f"invalid template {source_path}: mixed line endings")
    newline_sequence = next(iter(newline_sequences), b"\n").decode()
    environment = jinja2.sandbox.SandboxedEnvironment(
        undefined=jinja2.StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
        newline_sequence=newline_sequence,
    )
    environment.globals.clear()
    environment.filters.clear()
    environment.finalize = _template_scalar
    try:
        parsed = environment.parse(content.decode())
        for node in parsed.find_all(jinja2.nodes.Node):
            if not isinstance(node, _TEMPLATE_NODES):
                raise ValueError(
                    f"unsupported template construct: {node.__class__.__name__}"
                )
            if isinstance(node, jinja2.nodes.Name) and node.name not in variables:
                raise ValueError(f"unknown template field {node.name!r}")
        return environment.from_string(parsed).render(variables).encode()
    except (RecursionError, IndentationError) as error:
        raise ValueError(
            f"invalid template {source_path}: expression nesting is too deep"
        ) from error
    except (jinja2.TemplateError, ValueError, TypeError) as error:
        raise ValueError(f"invalid template {source_path}: {error}") from error


def _template_scalar(value: object) -> str | int | float:
    if isinstance(value, jinja2.Undefined):
        return str(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return value
    raise ValueError("template output must be a scalar value")


def compile_source(
    committed_source: CommittedSource,
    target_definition: routing.TargetDefinition,
    operating_system: accounts.OperatingSystem,
) -> source.DesiredResourceSet:
    resources = _compile_resources(committed_source, operating_system)
    return source.DesiredResourceSet(
        source_revision=committed_source.source_revision,
        target_definition=target_definition,
        operating_system=operating_system,
        resources=resources,
    )


def compile_worktree(
    worktree_source: WorktreeSource,
    operating_system: accounts.OperatingSystem,
) -> source.CompiledResources:
    return source.CompiledResources(
        _compile_resources(worktree_source, operating_system)
    )


def _compile_resources(
    parsed_source: ParsedSource,
    operating_system: accounts.OperatingSystem,
) -> tuple[source.DesiredResource, ...]:
    return tuple(
        _compile_file(file, operating_system) for file in parsed_source.layout.files
    )


def _compile_file(
    file: _SourceFile, operating_system: accounts.OperatingSystem
) -> source.DesiredResource:
    selected = file.selected
    path, policy = selected.destination, selected.policy
    if policy is None:
        try:
            target = filesystem.RelativeLinkTarget(file.content.decode())
            return source.SymbolicLinkResource(path, target)
        except UnicodeDecodeError as error:
            raise ValueError(f"link target at {path.value!r} must be UTF-8") from error
        except ValueError as error:
            raise ValueError(f"invalid link {path.value!r}: {error}") from error

    content = file.content
    if selected.source_path != path.value:
        content = _render_template(content, operating_system, selected.source_path)
    if policy.resource_kind is contract.ResourceKind.WHOLE_FILE:
        return source.WholeFileResource(path, content, policy.mode)
    try:
        document = structured.Document(policy.resource_kind, content)
        return source.DocumentResource(path, document, policy.mode)
    except ValueError as error:
        raise ValueError(f"invalid {selected.source_path}: {error}") from error
