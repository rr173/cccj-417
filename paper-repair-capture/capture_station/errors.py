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


class HandoverError(CaptureStationError):
    """Base class for the physical paper-volume handover workflow."""


class HandoverValidationError(HandoverError, ValidationError):
    """A handover request (ids, payload, scan shape) is invalid."""


class HandoverNotFoundError(HandoverError):
    """A barcode, package, seal, party, waybill or operation does not exist."""


class HandoverStateError(HandoverError):
    """A handover transition is illegal in the current state.

    Examples: mutating a sealed package, packing a volume held by another
    party, toggling suspension by a non-custodian, shipping a suspended
    volume, or reusing a seal number.
    """


class HandoverConflictError(HandoverError):
    """An idempotency/uniqueness conflict.

    The same operation number was reused with different content, a unique
    barcode/seal/package id was reused, or a volume is already committed to
    another open shipment.
    """


class HandoverRejectionError(HandoverError):
    """A shipment/receipt scan was rejected as a whole.

    Nothing from the rejected batch is applied.  ``reasons`` lists every
    detected business problem with a stable ``code`` (wrong_waybill,
    wrong_seal, duplicate_receipt, not_exposed, suspended, ...).
    """

    def __init__(self, message: str, reasons: list[dict] | None = None):
        super().__init__(message)
        self.reasons = list(reasons or [])


class MaterialsError(CaptureStationError):
    """Base class for material batch accounting and recall quarantine."""


class MaterialsValidationError(MaterialsError, ValidationError):
    """A material request (ids, weights, usage rows) is malformed."""


class MaterialsNotFoundError(MaterialsError):
    """A batch, treatment, recall or barcode does not exist."""


class MaterialsConflictError(MaterialsError):
    """An idempotency/uniqueness/version conflict.

    The same operation number was reused with different content, a batch or
    treatment id was reused, or a correction named a stale expected version.
    """


class MaterialsStateError(MaterialsError):
    """The recall/disposition transition is illegal in the current state."""


class MaterialsRejectionError(MaterialsError):
    """A mix, usage recording/correction or confirmation failed as a whole.

    Nothing was persisted.  ``reasons`` lists every detected accounting
    problem with a stable ``code`` (unknown_batch, insufficient_balance,
    missing_hit, stale_hit, duplicate_batch, ...).
    """

    def __init__(self, message: str, reasons: list[dict] | None = None):
        super().__init__(message)
        self.reasons = list(reasons or [])
