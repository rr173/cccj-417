"""Errors for the paper-repair portable capture station."""

from __future__ import annotations


class CaptureStationError(RuntimeError):
    """Base class for all station errors."""


class ValidationError(CaptureStationError, ValueError):
    """A request or identifier is invalid."""


class OperationConflictError(CaptureStationError):
    """The same operation id was reused with a different request."""


class UnknownRepairVersionError(CaptureStationError):
    """The requested repair version does not exist."""


class LeaseError(CaptureStationError):
    """A read credential is unknown, invalid, or released."""


class GroupNotReadableError(CaptureStationError):
    """An immutable photo group is missing or incomplete."""


class PowerLoss(CaptureStationError):
    """Raised by a fault injector after a simulated power cycle.

    The fault simulator catches this and starts a fresh station against the
    restarted disk model.  Real callers should normally never see it.
    """

    def __init__(self, point: str, detail: str | None = None):
        self.point = point
        self.detail = detail or ""
        super().__init__(f"simulated power loss at {point}: {self.detail}")


class FaultInjectionError(CaptureStationError):
    """A fault plan or simulator scenario is invalid."""


class QcError(CaptureStationError):
    """Base class for the dual-review quality-inspection workflow."""


class QcNotFoundError(QcError):
    """A QC order, batch or acceptance document does not exist."""


class QcStateError(QcError):
    """A QC operation is not allowed in the order's current state.

    Typical cases: releasing or mutating an already released order, advancing
    to a version that is not higher, or failing the release gate.
    """


class QcValidationError(QcError, ValidationError):
    """A QC request (reviewers, slots, items, mapping) is invalid."""


class QcConflictError(QcError):
    """A whole QC batch was rejected by an optimistic-concurrency check.

    No judgment from the batch is applied.  ``conflicts`` lists every
    detected problem (previous-judgment mismatch, stale offline round,
    duplicate/unknown slot, ...).
    """

    def __init__(self, message: str, conflicts: list[dict] | None = None):
        super().__init__(message)
        self.conflicts = list(conflicts or [])
