"""Failure categories the target runtime reports over the wire."""

from __future__ import annotations

import typing

from dotfleet import contract


class RuntimeErrorCategory(Exception):
    """A failure the controller distinguishes by its wire category."""

    category: typing.ClassVar[contract.WireErrorCategory]


ProtocolError = contract.RecordError
"""A request or stored record does not parse, or stored state is inconsistent.

The shared record parsers raise it, so it is also a `ValueError`.
"""


class TargetBusyError(RuntimeErrorCategory):
    """Another Dotfleet operation holds the account lock."""

    category = contract.WireErrorCategory.TARGET_BUSY


class TargetNotEnrolledError(RuntimeErrorCategory):
    """The account has no enrollment record."""

    category = contract.WireErrorCategory.TARGET_NOT_ENROLLED


class TargetIdentityMismatchError(RuntimeErrorCategory):
    """The account's identity UUID differs from the one the controller expects."""

    category = contract.WireErrorCategory.TARGET_IDENTITY_MISMATCH


class TargetObservationUnsupportedError(RuntimeErrorCategory):
    """A destination cannot be observed or managed safely on this account."""

    category = contract.WireErrorCategory.TARGET_OBSERVATION_UNSUPPORTED


class ApplyRejectedError(RuntimeErrorCategory):
    """This attempt changed no managed destination and accepted no new claims."""

    category = contract.WireErrorCategory.APPLY_REJECTED


class ApplyUncertainError(RuntimeErrorCategory):
    """Inspect the account to determine which decisions took effect."""

    category = contract.WireErrorCategory.APPLY_UNCERTAIN


def fresh_plan(message: str) -> ApplyRejectedError:
    return ApplyRejectedError(f"{message}. Preview a fresh plan")


def error_category(error: BaseException) -> contract.WireErrorCategory:
    if isinstance(error, OSError):
        return contract.WireErrorCategory.OS_ERROR
    if isinstance(error, RuntimeErrorCategory | contract.RecordError):
        return error.category
    return contract.WireErrorCategory.TARGET_EXECUTION_FAILED


def error_name(error: BaseException) -> str:
    return error_category(error).value
