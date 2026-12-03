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
