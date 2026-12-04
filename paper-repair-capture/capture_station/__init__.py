"""Paper-restoration portable capture station simulation.

The package implements a persistence-first, idempotent photo submission
protocol with atomic page-directory publication, durable read leases and
reference-counted reclamation.  Standard-library only.
"""

from .errors import (
    CaptureStationError,
    GroupNotReadableError,
    HandoverConflictError,
    HandoverError,
    HandoverNotFoundError,
    HandoverRejectionError,
    HandoverStateError,
    HandoverValidationError,
    LeaseError,
    MaterialsConflictError,
    MaterialsError,
    MaterialsNotFoundError,
    MaterialsRejectionError,
    MaterialsStateError,
    MaterialsValidationError,
    OperationConflictError,
    QcConflictError,
    QcError,
    QcNotFoundError,
    QcStateError,
    QcValidationError,
    PowerLoss,
    UnknownRepairVersionError,
    ValidationError,
)
from .faults import ALL_CRASH_POINTS, FaultController, FaultPoints
from .fs import LocalDisk, SimulatedPowerDisk
from .handover import (
    HandoverService,
    ReceiptRequest,
    Scan,
    ShipmentRequest,
)
from .materials import MaterialsService, RecallDispositionConfirmation
from .model import (
    MAX_PHOTOS_PER_SUBMISSION,
    PageDirectory,
    PhotoInput,
    ReadCredential,
    SubmitRequest,
    SubmitResult,
)
from .qc import BatchItem, QcService, SlotAssignment
from .station import CaptureStation, GCResult
from .testing import deterministic_photo, make_demo_request, test_bytes

__all__ = [
    "CaptureStation",
    "GCResult",
    "QcService",
    "SlotAssignment",
    "BatchItem",
    "HandoverService",
    "MaterialsService",
    "RecallDispositionConfirmation",
    "ShipmentRequest",
    "ReceiptRequest",
    "Scan",
    "LocalDisk",
    "SimulatedPowerDisk",
    "FaultController",
    "FaultPoints",
    "ALL_CRASH_POINTS",
    "PowerLoss",
    "CaptureStationError",
    "ValidationError",
    "OperationConflictError",
    "UnknownRepairVersionError",
    "LeaseError",
    "GroupNotReadableError",
    "QcError",
    "QcNotFoundError",
    "QcStateError",
    "QcValidationError",
    "QcConflictError",
    "HandoverError",
    "HandoverValidationError",
    "HandoverNotFoundError",
    "HandoverStateError",
    "HandoverConflictError",
    "HandoverRejectionError",
    "MaterialsError",
    "MaterialsValidationError",
    "MaterialsNotFoundError",
    "MaterialsStateError",
    "MaterialsConflictError",
    "MaterialsRejectionError",
    "MAX_PHOTOS_PER_SUBMISSION",
    "PhotoInput",
    "SubmitRequest",
    "SubmitResult",
    "PageDirectory",
    "ReadCredential",
    "deterministic_photo",
    "make_demo_request",
    "test_bytes",
]

__version__ = "1.0.0"
