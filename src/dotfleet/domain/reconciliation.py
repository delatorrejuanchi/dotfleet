"""Determine one destination's effects from Git, disk and this source's history."""

import dataclasses

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import (
    merge,
    ownership,
    permissions,
    policy,
    resolution,
    source,
    structured,
)
from dotfleet.domain.observation import ResourceState
from dotfleet.domain.transition import (
    AcceptedDecision,
    BlockedDecision,
    Conflict,
    ConflictReason,
    FilesystemOperation,
    NoResolution,
    RemoveResource,
    ResolutionDecision,
    ResourceDecision,
    SetFileMode,
    WholeContentResolution,
    WriteFile,
    WriteSymbolicLink,
)


def _reason(decision: resolution.Unresolved, withdrawn: bool) -> ConflictReason:
    if withdrawn:
        return ConflictReason.LOCAL_EDIT_ON_WITHDRAWAL
    match decision:
        case resolution.Unresolved.NEW_TO_SOURCE:
            return ConflictReason.NEW_TO_SOURCE
        case resolution.Unresolved.LOCAL_EDIT:
            return ConflictReason.LOCAL_EDIT
        case resolution.Unresolved.SOURCE_CHANGED:
            return ConflictReason.SOURCE_CHANGED


def _file_conflict(
    state: ResourceState, reason: ConflictReason, detail: str | None = None
) -> BlockedDecision:
    return BlockedDecision(
        Conflict(
            state.destination,
            reason,
            WholeContentResolution(tuple(policy.ContentChoice)),
            detail,
        )
    )


def _whole(
    state: ResourceState, choice: policy.ContentChoice | None
) -> ResourceDecision:
    """Treat a whole file's bytes and permission bits as one decision."""
    resource, previous, observed = state.desired, state.previous, state.observed
    assert not isinstance(resource, source.DocumentResource)
    assert not isinstance(previous, ownership.DocumentHistory)
    installed = observed.content
    assert isinstance(
        installed,
        filesystem.MissingContent
        | filesystem.FileContent
        | filesystem.SymbolicLinkContent,
    )

    prior = ownership.accepted_permissions(previous)
    old = (
        previous.declared if previous else None,
        prior.source_mode.value if prior else None,
    )
    accepted = (
        previous.accepted if previous else None,
        prior.accepted_mode.value if prior and prior.accepted_mode else None,
    )
    mode = resource.mode if isinstance(resource, source.WholeFileResource) else None
    desired = (
        source.desired_content(resource) if resource else filesystem.MissingContent()
    )
    wanted = (ownership.fingerprint(desired), mode.value if mode else None)
    have = (
        ownership.fingerprint(installed),
        observed.mode.value if observed.mode else None,
    )
    decision = resolution.decide(
        previous_source=old,
        accepted=accepted,
        source=wanted,
        installed=have,
        absent=(None, None),
        choice=choice,
    )
    if mode and observed.mode and mode.value != observed.mode.value:
        can_tighten = permissions.can_tighten(observed.mode, mode)
        if (
            decision is resolution.Unresolved.NEW_TO_SOURCE
            and installed == desired
            and can_tighten
        ):
            decision = resolution.Automatic.UPDATE
        if isinstance(decision, resolution.Unresolved) or (
            decision is resolution.Automatic.UPDATE and not can_tighten
        ):
            reason = (
                _reason(decision, False)
                if isinstance(decision, resolution.Unresolved) and installed != desired
                else ConflictReason.FILE_PERMISSIONS
            )
            return _file_conflict(
                state,
                reason,
                f"Installed mode {observed.mode}, source mode {mode}. "
                "This choice covers content and permissions.",
            )
    if isinstance(decision, resolution.Unresolved):
        detail = None
        if (
            resource is None
            and prior
            and prior.accepted_mode
            and observed.mode
            and prior.accepted_mode != observed.mode
        ):
            detail = (
                f"Installed mode {observed.mode}, previously accepted "
                f"{prior.accepted_mode}."
            )
        return _file_conflict(state, _reason(decision, resource is None), detail)

    resolutions = (
        (ResolutionDecision(decision, permissions_only=installed == desired),)
        if isinstance(decision, policy.ContentChoice)
        else ()
    )
    if decision in (resolution.Automatic.RETAIN, policy.ContentChoice.INSTALLED):
        entry = (
            ownership.agreement(resource, installed, mode=observed.mode)
            if resource
            else None
        )
        return AcceptedDecision(entry, resolutions=resolutions)

    operation: FilesystemOperation | None = None
    destination = state.destination
    if resource is None:
        if not isinstance(installed, filesystem.MissingContent):
            operation = RemoveResource(destination, observed)
        return AcceptedDecision(None, operation, resolutions)
    if isinstance(resource, source.SymbolicLinkResource):
        if desired != installed:
            operation = WriteSymbolicLink(destination, observed, resource.target)
    elif desired != installed:
        operation = WriteFile(destination, observed, resource.content, resource.mode)
    elif mode and observed.mode and mode.value != observed.mode.value:
        operation = SetFileMode(destination, observed, mode)

    entry = ownership.agreement(
        resource, desired, mode=filesystem.ObservedMode(mode.value) if mode else None
    )
    return AcceptedDecision(entry, operation, resolutions)


def _missing_document(
    state: ResourceState, choice: policy.ContentChoice | None
) -> ResourceDecision:
    """No individual key exists to choose until the document is restored."""
    resource, previous = state.desired, state.previous
    if resource is None:
        return AcceptedDecision(None)
    assert isinstance(resource, source.DocumentResource)
    assert previous is None or isinstance(previous, ownership.DocumentHistory)
    declared = ownership.document_agreement(resource, resource.document)
    decision = resolution.decide(
        previous_source=previous.declared if previous else None,
        accepted=previous.accepted if previous else None,
        source=declared.declared,
        installed=None,
        absent=None,
        choice=choice,
    )
    if isinstance(decision, resolution.Unresolved):
        return _file_conflict(state, _reason(decision, False))

    resolutions = (
        (ResolutionDecision(decision),)
        if isinstance(decision, policy.ContentChoice)
        else ()
    )
    if decision in (resolution.Automatic.RETAIN, policy.ContentChoice.INSTALLED):
        return AcceptedDecision(
            dataclasses.replace(declared, accepted=None),
            resolutions=resolutions,
        )
    return AcceptedDecision(
        declared,
        WriteFile(
            state.destination, state.observed, resource.document.content, resource.mode
        ),
        resolutions,
        document=resource.document,
    )


def _structured_resolutions(
    result: merge.StructuredMerge,
) -> tuple[ResolutionDecision, ...]:
    out: list[ResolutionDecision] = []
    for side in (policy.ContentChoice.INSTALLED, policy.ContentChoice.SOURCE):
        paths = result.paths_for(side)
        if paths:
            scope = (
                result.scope_changes if side is policy.ContentChoice.INSTALLED else ()
            )
            out.append(ResolutionDecision(side, paths, scope))
    return tuple(out)


def _document(
    state: ResourceState,
    choices: policy.DestinationChoices,
) -> ResourceDecision:
    """An empty declaration withdraws all prior keys without removing the file."""
    resource, previous, observed = state.desired, state.previous, state.observed
    assert resource is None or isinstance(resource, source.DocumentResource)
    assert previous is None or isinstance(previous, ownership.DocumentHistory)
    assert isinstance(observed.content, filesystem.FileContent)
    assert observed.mode is not None
    if resource and (
        issue := permissions.unsupported_document_mode_conflict(resource, observed.mode)
    ):
        return BlockedDecision(issue)
    destination = state.destination
    try:
        installed = state.installed_document
        assert installed is not None
        result = merge.merge_structured(
            previous.declared if previous else {},
            previous.accepted if previous and previous.accepted is not None else {},
            state.source_document,
            installed,
            key_choices={path: rule.choice for path, rule in choices.keys.items()},
        )
    except merge.InvalidKeyChoice as error:
        raise policy.InvalidChoice(choices.keys[error.path], str(error)) from error
    except structured.StructuredContentError as error:
        return _blocked_write(
            state, ConflictReason.INVALID_STRUCTURED_CONTENT, str(error)
        )

    if unresolved := result.unresolved:
        return BlockedDecision(
            Conflict(destination, ConflictReason.for_keys(unresolved), unresolved)
        )
    operation: FilesystemOperation | None = None
    if result.content != observed.content.content:
        mode = observed.mode.value
        if resource:
            mode &= resource.mode.value
        try:
            publish_mode = filesystem.FileMode(mode)
        except ValueError:
            return _blocked_write(state, ConflictReason.UNSUPPORTED_OBSERVED_MODE)
        operation = WriteFile(
            destination,
            observed,
            result.content,
            publish_mode,
            removed_paths=result.removed_paths,
        )
    elif resource:
        operation = permissions.document_mode_operation(resource, observed)
    return AcceptedDecision(
        ownership.document_agreement(resource, result.document) if resource else None,
        operation,
        _structured_resolutions(result),
        document=result.document,
    )


def _blocked_write(
    state: ResourceState, reason: ConflictReason, detail: str | None = None
) -> BlockedDecision:
    """A withdrawal can release the path even when no write is possible."""
    options = (
        WholeContentResolution((policy.ContentChoice.INSTALLED,))
        if state.desired is None
        else NoResolution()
    )
    return BlockedDecision(Conflict(state.destination, reason, options, detail))


def _select(
    inputs: ResourceState,
    choices: policy.DestinationChoices,
) -> ResourceDecision:
    """Reconcile one destination against this source's accepted history."""
    destination = inputs.destination
    if change := inputs.kind_change:
        return BlockedDecision(
            Conflict(
                destination,
                ConflictReason.OWNERSHIP_SCOPE,
                detail=f"cannot convert {change[0].value} to {change[1].value}. "
                "Withdraw this path from the source first",
            )
        )
    kind = inputs.resource_kind
    installed = inputs.observed.content
    choice = choices.file.choice if choices.file else None
    if (
        inputs.desired is None
        and choice is policy.ContentChoice.INSTALLED
        and not isinstance(installed, filesystem.MissingContent)
    ):
        return AcceptedDecision(None, resolutions=(ResolutionDecision(choice),))
    if kind.is_document and isinstance(installed, filesystem.FileContent):
        if choices.file:
            raise policy.InvalidChoice(
                choices.file,
                f"choose individual keys in {destination} using PATH#/key",
            )
        return _document(inputs, choices)
    if choices.keys:
        raise policy.InvalidChoice(
            next(iter(choices.keys.values())),
            f"key choices require an existing merged document at {destination}",
        )
    if kind.is_document and isinstance(installed, filesystem.MissingContent):
        return _missing_document(inputs, choice)
    if (
        isinstance(installed, filesystem.MissingContent)
        or (
            kind is contract.ResourceKind.WHOLE_FILE
            and isinstance(installed, filesystem.FileContent)
        )
        or (
            kind is contract.ResourceKind.SYMBOLIC_LINK
            and isinstance(installed, filesystem.SymbolicLinkContent)
        )
    ):
        return _whole(inputs, choice)
    return _blocked_write(inputs, ConflictReason.RESOURCE_KIND)


def decide(
    inputs: ResourceState,
    choices: policy.DestinationChoices,
) -> ResourceDecision:
    """Check the access required by the chosen operation, even during preview."""
    decision = _select(inputs, choices)
    if (
        not inputs.observed.parent_writable
        and isinstance(decision, AcceptedDecision)
        and isinstance(
            decision.operation, WriteFile | WriteSymbolicLink | RemoveResource
        )
    ):
        return _blocked_write(
            inputs,
            ConflictReason.PARENT_NOT_WRITABLE,
            "Check write and search permissions on the parent directory.",
        )
    return decision
