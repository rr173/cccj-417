"""Physical paper-volume handover service (实体纸本交接).

This module adds the physical-custody layer on top of the existing capture
station / dual-review QC backend.  It simulates three local roles sharing
one durable ticket root:

* **工作室 (studio)** registers every physical 册 (volume) by unique barcode
  with its repair id and current custodian, packs volumes into 内盒 (inner
  boxes) or directly into 外箱 (outer boxes; outers may contain inners),
  seals packages with globally unique 封签号 (seal numbers), breaks seals
  and re-packs before shipment, and hands sealed packages to a carrier.
* **承运人 (carrier)** takes custody of a whole shipment at 交运 (shipment),
  may register/clear per-volume suspension (e.g. moisture) in transit, and
  remains custodian of everything not yet received.
* **接收馆 (receiving library)** scans a waybill (运单): an intact seal
  allows whole-package receipt (整箱/整盒点收); after a seal-break
  registration the exposed inner boxes (by intact seals) or individual
  volumes may be received.  Only the scanned scope transfers custody.

Invariants enforced here
------------------------

* Every barcode and every inner box belongs to at most one package at a
  time; package containment is a forest (outers contain inners; inners
  contain volumes).
* Seal numbers are unique forever; a sealed package and its contents are
  immutable until its seal is reported broken; re-sealing requires a new
  seal number.
* A shipment names several independent, currently sealed packages and, for
  every volume in their trees, one formally released QC acceptance sheet
  (``ACC-...``) belonging to that volume's repair.  Every volume must still
  be held by the sender and must not be suspended.  The whole batch moves
  to the carrier atomically; the waybill freezes the shipment-time package
  tree, seals and per-volume acceptance numbers.
* Suspension is a per-volume release hold that follows the volume through
  custody changes (including receipt of suspended volumes) and blocks only
  the next shipment; it never touches the original photo QC conclusion.
* Receipt scans are validated against the frozen waybill: wrong waybill,
  wrong seal, duplicate receipt, partial-package receipt and scanning a
  single volume/child box from inside a still-sealed ancestor are all
  rejected as a whole batch.  Seal-break registration alone never moves
  custody.
* Shipment and receipt carry stable operation ids.  Same id + same content
  replays the stored result; same id + different content is a conflict.
* The global handover flock makes multi-process check-and-commit atomic and
  guarantees a volume can never be committed to two open (uncompleted)
  shipments.  Every fact is an atomic JSON ticket under
  ``<ticket_root>/handover/``; restart with a fresh ``HandoverService``
  sees all confirmed custody results.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence

from .errors import (
    HandoverConflictError,
    HandoverNotFoundError,
    HandoverRejectionError,
    HandoverStateError,
    HandoverValidationError,
    QcError,
    QcNotFoundError,
)
from .model import canonical_json, now_iso, sha256_bytes, validate_identifier
from .stores import list_json_names, read_json, write_json

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .station import CaptureStation

SCHEMA_PARTY = "paper-handover-party/v1"
SCHEMA_VOLUME = "paper-handover-volume/v1"
SCHEMA_PACKAGE = "paper-handover-package/v1"
SCHEMA_SEAL = "paper-handover-seal/v1"
SCHEMA_WAYBILL = "paper-handover-waybill/v1"
SCHEMA_OPERATION = "paper-handover-operation/v1"

ROLE_STUDIO = "studio"
ROLE_CARRIER = "carrier"
ROLE_LIBRARY = "library"
ROLE_OTHER = "other"

_ROLE_ALIASES = {
    "studio": ROLE_STUDIO,
    "workshop": ROLE_STUDIO,
    "atelier": ROLE_STUDIO,
    "工作室": ROLE_STUDIO,
    "修复室": ROLE_STUDIO,
    "修复工作室": ROLE_STUDIO,
    "carrier": ROLE_CARRIER,
    "courier": ROLE_CARRIER,
    "logistics": ROLE_CARRIER,
    "承运人": ROLE_CARRIER,
    "承运方": ROLE_CARRIER,
    "承运": ROLE_CARRIER,
    "物流": ROLE_CARRIER,
    "运输方": ROLE_CARRIER,
    "library": ROLE_LIBRARY,
    "museum": ROLE_LIBRARY,
    "archive": ROLE_LIBRARY,
    "receiver": ROLE_LIBRARY,
    "recipient": ROLE_LIBRARY,
    "接收馆": ROLE_LIBRARY,
    "接收方": ROLE_LIBRARY,
    "图书馆": ROLE_LIBRARY,
    "博物馆": ROLE_LIBRARY,
    "馆方": ROLE_LIBRARY,
    "other": ROLE_OTHER,
}

KIND_INNER = "inner"
KIND_OUTER = "outer"

_PACKAGE_KIND_ALIASES = {
    "inner": KIND_INNER,
    "inner_box": KIND_INNER,
    "innerbox": KIND_INNER,
    "in": KIND_INNER,
    "small_box": KIND_INNER,
    "内盒": KIND_INNER,
    "内箱": KIND_INNER,
    "小盒": KIND_INNER,
    "outer": KIND_OUTER,
    "outer_box": KIND_OUTER,
    "outerbox": KIND_OUTER,
    "out": KIND_OUTER,
    "big_box": KIND_OUTER,
    "外箱": KIND_OUTER,
    "外盒": KIND_OUTER,
    "大箱": KIND_OUTER,
}

SCAN_PACKAGE = "package"
SCAN_VOLUME = "volume"

_SCAN_TYPE_ALIASES = {
    "package": SCAN_PACKAGE,
    "box": SCAN_PACKAGE,
    "whole": SCAN_PACKAGE,
    "whole_package": SCAN_PACKAGE,
    "whole-package": SCAN_PACKAGE,
    "seal": SCAN_PACKAGE,
    "sealed_package": SCAN_PACKAGE,
    "整箱": SCAN_PACKAGE,
    "整盒": SCAN_PACKAGE,
    "整封": SCAN_PACKAGE,
    "整包": SCAN_PACKAGE,
    "包装": SCAN_PACKAGE,
    "封签": SCAN_PACKAGE,
    "volume": SCAN_VOLUME,
    "book": SCAN_VOLUME,
    "single": SCAN_VOLUME,
    "item": SCAN_VOLUME,
    "barcode": SCAN_VOLUME,
    "册": SCAN_VOLUME,
    "单册": SCAN_VOLUME,
    "纸本": SCAN_VOLUME,
    "条码": SCAN_VOLUME,
}

# Stable rejection reason codes (the CLI and external tests can branch on them).
CODE_WRONG_WAYBILL = "wrong_waybill"
CODE_WRONG_SEAL = "wrong_seal"
CODE_PACKAGE_NOT_ON_WAYBILL = "package_not_on_waybill"
CODE_BARCODE_NOT_ON_WAYBILL = "barcode_not_on_waybill"
CODE_DUPLICATE_RECEIPT = "duplicate_receipt"
CODE_PACKAGE_PARTIALLY_RECEIVED = "package_partially_received"
CODE_NOT_EXPOSED = "not_exposed"
CODE_SEAL_BROKEN = "seal_already_broken"
CODE_NO_SEAL = "package_has_no_seal"
CODE_SUSPENDED = "volume_suspended"
CODE_NOT_HELD_BY_SENDER = "not_held_by_sender"
CODE_CUSTODY_MISMATCH = "custody_mismatch"
CODE_ALREADY_ON_SHIPMENT = "already_on_open_shipment"
CODE_PACKAGE_OVERLAP = "packages_overlap"
CODE_UNKNOWN_ACCEPTANCE = "unknown_acceptance"
CODE_ACCEPTANCE_NOT_RELEASED = "acceptance_not_released"
CODE_ACCEPTANCE_REPAIR_MISMATCH = "acceptance_repair_mismatch"
CODE_MISSING_ACCEPTANCE = "missing_acceptance"
CODE_EXTRA_ACCEPTANCE = "extra_acceptance"
CODE_BATCH_OVERLAP = "batch_scope_overlap"
CODE_IDEMPOTENCY_CONFLICT = "idempotency_conflict"
CODE_RECALL_PENDING = "recall_pending"


def normalize_role(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HandoverValidationError(f"party role must be a non-empty string, got {value!r}")
    key = value.strip().lower()
    role = _ROLE_ALIASES.get(key) or _ROLE_ALIASES.get(value.strip())
    if role is None:
        raise HandoverValidationError(
            f"unknown party role {value!r}; expected studio/carrier/library/other "
            "(工作室/承运人/接收馆)"
        )
    return role


def normalize_package_kind(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HandoverValidationError(f"package kind must be inner/outer, got {value!r}")
    kind = _PACKAGE_KIND_ALIASES.get(value.strip().lower()) or _PACKAGE_KIND_ALIASES.get(value.strip())
    if kind is None:
        raise HandoverValidationError(f"unknown package kind {value!r}; expected 'inner' (内盒) or 'outer' (外箱)")
    return kind


def normalize_scan_type(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HandoverValidationError(f"scan type must be 'package' or 'volume', got {value!r}")
    scan_type = _SCAN_TYPE_ALIASES.get(value.strip().lower()) or _SCAN_TYPE_ALIASES.get(value.strip())
    if scan_type is None:
        raise HandoverValidationError(
            f"unknown scan type {value!r}; expected 'package' (整封包装) or 'volume' (单册)"
        )
    return scan_type


def _check_id(value: Any, kind: str) -> str:
    if not isinstance(value, str):
        raise HandoverValidationError(f"{kind} must be a string, got {type(value).__name__}")
    text = value.strip()
    try:
        return validate_identifier(text, kind)
    except ValueError as exc:
        raise HandoverValidationError(str(exc)) from exc


def _optional_id(value: Any, kind: str) -> str | None:
    if value is None:
        return None
    return _check_id(value, kind)


@dataclass(frozen=True)
class Scan:
    """One scanned line in a receipt operation."""

    scan_type: str
    seal_no: str | None = None
    package_id: str | None = None
    barcode: str | None = None

    @classmethod
    def coerce(cls, value: "Scan | Mapping[str, Any]") -> "Scan":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise HandoverValidationError("receipt scan must be a mapping")
        scan_type = normalize_scan_type(value.get("type", value.get("scan", value.get("kind"))))
        seal_no = _optional_id(value.get("seal_no", value.get("seal")), "seal_no")
        package_id = _optional_id(value.get("package_id", value.get("package")), "package_id")
        barcode = _optional_id(value.get("barcode", value.get("volume", value.get("code"))), "barcode")
        if scan_type == SCAN_PACKAGE:
            if not seal_no and not package_id:
                raise HandoverValidationError(
                    "a whole-package scan requires seal_no or package_id"
                )
        elif not barcode:
            raise HandoverValidationError("a volume scan requires barcode")
        return cls(scan_type=scan_type, seal_no=seal_no, package_id=package_id, barcode=barcode)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.scan_type,
            "seal_no": self.seal_no,
            "package_id": self.package_id,
            "barcode": self.barcode,
        }

    def fingerprint_dict(self) -> dict[str, Any]:
        return {
            "type": self.scan_type,
            "seal_no": self.seal_no,
            "package_id": self.package_id,
            "barcode": self.barcode,
        }


@dataclass(frozen=True)
class ShipmentRequest:
    """A 交运 operation: one operation id (= waybill number) and the packed scope."""

    operation_id: str
    sender: str
    carrier: str
    receiver: str
    packages: tuple[str, ...]
    volume_acceptances: dict[str, str]
    operator: str = "local-entry"

    @classmethod
    def coerce(cls, value: "ShipmentRequest | Mapping[str, Any]") -> "ShipmentRequest":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise HandoverValidationError("shipment request must be a mapping")
        operation_id = _check_id(value.get("operation_id", value.get("op", value.get("waybill_id"))), "operation_id")
        sender = _check_id(value.get("sender", value.get("shipper", value.get("from_party"))), "sender")
        carrier = _check_id(value.get("carrier", value.get("carrier_party")), "carrier")
        receiver = _check_id(
            value.get(
                "receiver",
                value.get("receiver_party", value.get("library", value.get("recipient"))),
            ),
            "receiver",
        )
        raw_packages = value.get("packages", value.get("package_ids", value.get("top_level_packages")))
        if not isinstance(raw_packages, Sequence) or isinstance(raw_packages, (str, bytes)):
            raise HandoverValidationError("shipment request requires a non-empty 'packages' list")
        packages = tuple(_check_id(item, "package_id") for item in raw_packages)
        if not packages:
            raise HandoverValidationError("shipment request requires at least one package")
        if len(set(packages)) != len(packages):
            raise HandoverValidationError("shipment 'packages' list contains duplicates")

        raw_acceptances = value.get(
            "volume_acceptances", value.get("acceptances", value.get("acceptance_by_barcode"))
        )
        acceptances: dict[str, str] = {}
        if isinstance(raw_acceptances, Mapping):
            for barcode, acceptance_id in raw_acceptances.items():
                bc = _check_id(barcode, "barcode")
                acc = _check_id(acceptance_id, "acceptance_id")
                acceptances[bc] = acc
        elif isinstance(raw_acceptances, Sequence) and not isinstance(raw_acceptances, (str, bytes)):
            for item in raw_acceptances:
                if not isinstance(item, Mapping):
                    raise HandoverValidationError(
                        "volume_acceptances list items must be {barcode, acceptance_id} objects"
                    )
                bc = _check_id(item.get("barcode", item.get("volume")), "barcode")
                acc = _check_id(item.get("acceptance_id", item.get("acceptance")), "acceptance_id")
                acceptances[bc] = acc
        else:
            raise HandoverValidationError(
                "shipment request requires 'volume_acceptances' as {barcode: acceptance_id} "
                "or a list of {barcode, acceptance_id}"
            )
        if not acceptances:
            raise HandoverValidationError("shipment request requires at least one volume acceptance")

        operator = str(value.get("operator") or "local-entry").strip()
        if not operator or any(ord(ch) < 0x20 for ch in operator):
            raise HandoverValidationError("operator must be visible non-empty text")
        return cls(
            operation_id=operation_id,
            sender=sender,
            carrier=carrier,
            receiver=receiver,
            packages=packages,
            volume_acceptances=acceptances,
            operator=operator[:64],
        )

    def fingerprint(self) -> str:
        payload = {
            "operation_id": self.operation_id,
            "sender": self.sender,
            "carrier": self.carrier,
            "receiver": self.receiver,
            "packages": list(self.packages),
            "volume_acceptances": dict(sorted(self.volume_acceptances.items())),
            "operator": self.operator,
        }
        return sha256_bytes(canonical_json(payload))

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "sender": self.sender,
            "carrier": self.carrier,
            "receiver": self.receiver,
            "packages": list(self.packages),
            "volume_acceptances": dict(sorted(self.volume_acceptances.items())),
            "operator": self.operator,
        }


@dataclass(frozen=True)
class ReceiptRequest:
    """A 点收 operation: one operation id against one waybill and scanned lines."""

    operation_id: str
    waybill_id: str
    scans: tuple[Scan, ...]
    operator: str = "library-clerk"

    @classmethod
    def coerce(cls, value: "ReceiptRequest | Mapping[str, Any]") -> "ReceiptRequest":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise HandoverValidationError("receipt request must be a mapping")
        operation_id = _check_id(value.get("operation_id", value.get("op")), "operation_id")
        waybill_id = _check_id(value.get("waybill_id", value.get("waybill", value.get("tracking"))), "waybill_id")
        raw_scans = value.get("scans", value.get("items", value.get("scan_lines")))
        if not isinstance(raw_scans, Sequence) or isinstance(raw_scans, (str, bytes)):
            raise HandoverValidationError("receipt request requires a non-empty 'scans' list")
        scans = tuple(Scan.coerce(item) for item in raw_scans)
        if not scans:
            raise HandoverValidationError("receipt request requires at least one scan")
        operator = str(value.get("operator") or "library-clerk").strip()
        if not operator or any(ord(ch) < 0x20 for ch in operator):
            raise HandoverValidationError("operator must be visible non-empty text")
        return cls(
            operation_id=operation_id,
            waybill_id=waybill_id,
            scans=scans,
            operator=operator[:64],
        )

    def fingerprint(self) -> str:
        payload = {
            "operation_id": self.operation_id,
            "waybill_id": self.waybill_id,
            "scans": [scan.fingerprint_dict() for scan in self.scans],
            "operator": self.operator,
        }
        return sha256_bytes(canonical_json(payload))

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "waybill_id": self.waybill_id,
            "scans": [scan.to_dict() for scan in self.scans],
            "operator": self.operator,
        }


class HandoverService:
    """Durable physical-handover workflow bound to a :class:`CaptureStation`."""

    def __init__(self, station: "CaptureStation") -> None:
        self.station = station
        self.disk = station.disk
        self.layout = station.layout

    # ------------------------------------------------------------------
    # Paths and locking
    # ------------------------------------------------------------------

    def _party_path(self, party_id: str):
        return self.layout.handover_parties / f"{party_id}.json"

    def _volume_path(self, barcode: str):
        return self.layout.handover_volumes / f"{barcode}.json"

    def _package_path(self, package_id: str):
        return self.layout.handover_packages / f"{package_id}.json"

    def _seal_path(self, seal_no: str):
        return self.layout.handover_seals / f"{seal_no}.json"

    def _waybill_path(self, waybill_id: str):
        return self.layout.handover_waybills / f"{waybill_id}.json"

    def _operation_path(self, operation_id: str):
        return self.layout.handover_operations / f"{operation_id}.json"

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        # One global handover lock: the domain is a small local simulation and
        # every multi-aggregate check-and-commit must be atomic across
        # processes.  The lock file is shared via flock(2).
        with self.disk.lock(self.layout.handover_locks / "handover-global.lock"):
            yield

    @contextmanager
    def _recall_transaction(self) -> Iterator[None]:
        """Shipment/disposition transaction ordered material -> handover.

        A new shipment must be checked against the material ledger and its
        recall quarantine in the same critical section as the custody
        commit, so a disposition confirmation or usage correction can never
        interleave between the gate check and the waybill write.  The
        material lock is always taken before the handover lock; the
        materials service only ever takes the material lock on its own.
        """
        with self.disk.lock(self.layout.material_locks / "materials-global.lock"):
            with self.disk.lock(self.layout.handover_locks / "handover-global.lock"):
                yield

    def _load(self, path) -> dict[str, Any] | None:
        return read_json(self.disk, path)

    def _save(self, path, record: Mapping[str, Any]) -> None:
        write_json(self.disk, path, record)

    def _load_party(self, party_id: str) -> dict[str, Any] | None:
        return self._load(self._party_path(party_id))

    def _require_party_record(self, party_id: str) -> dict[str, Any]:
        party = self._load_party(party_id)
        if party is None:
            raise HandoverNotFoundError(f"party {party_id!r} is not registered")
        return party

    def _party_role(self, party_id: str) -> str:
        party = self._load_party(party_id)
        return str(party["role"]) if party is not None else ROLE_OTHER

    def _load_volume(self, barcode: str) -> dict[str, Any] | None:
        return self._load(self._volume_path(barcode))

    def _require_volume(self, barcode: str) -> dict[str, Any]:
        volume = self._load_volume(barcode)
        if volume is None:
            raise HandoverNotFoundError(f"barcode {barcode!r} is not registered")
        return volume

    def _load_package(self, package_id: str) -> dict[str, Any] | None:
        return self._load(self._package_path(package_id))

    def _require_package(self, package_id: str) -> dict[str, Any]:
        package = self._load_package(package_id)
        if package is None:
            raise HandoverNotFoundError(f"package {package_id!r} does not exist")
        return package

    def _load_seal(self, seal_no: str) -> dict[str, Any] | None:
        return self._load(self._seal_path(seal_no))

    def _load_waybill(self, waybill_id: str) -> dict[str, Any] | None:
        return self._load(self._waybill_path(waybill_id))

    def _require_waybill(self, waybill_id: str) -> dict[str, Any]:
        waybill = self._load_waybill(waybill_id)
        if waybill is None:
            raise HandoverNotFoundError(f"waybill {waybill_id!r} does not exist")
        return waybill

    def _load_operation(self, operation_id: str) -> dict[str, Any] | None:
        return self._load(self._operation_path(operation_id))

    # ------------------------------------------------------------------
    # Parties (local entry simulating studio / carrier / receiving library)
    # ------------------------------------------------------------------

    def register_party(self, party_id: str, role: str, name: str | None = None) -> dict[str, Any]:
        party_id = _check_id(party_id, "party_id")
        party_role = normalize_role(role)
        display = (name or party_id).strip()
        if not display or any(ord(ch) < 0x20 for ch in display):
            raise HandoverValidationError("party name must be visible non-empty text")
        with self._transaction():
            existing = self._load_party(party_id)
            if existing is not None:
                if existing.get("role") != party_role or existing.get("name") != display:
                    raise HandoverConflictError(
                        f"party {party_id!r} already registered as "
                        f"role={existing.get('role')!r} name={existing.get('name')!r}; "
                        "registration cannot change identity"
                    )
                return {"party": existing, "idempotent_replay": True}
            record = {
                "schema": SCHEMA_PARTY,
                "party_id": party_id,
                "role": party_role,
                "name": display[:128],
                "registered_at": now_iso(),
            }
            self._save(self._party_path(party_id), record)
            return {"party": record, "idempotent_replay": False}

    def get_party(self, party_id: str) -> dict[str, Any]:
        return self._require_party_record(_check_id(party_id, "party_id"))

    def list_parties(self) -> list[dict[str, Any]]:
        parties = []
        for name in list_json_names(self.disk, self.layout.handover_parties):
            parties.append(json_load(self.disk, self.layout.handover_parties / name))
        parties.sort(key=lambda item: str(item.get("party_id")))
        return parties

    # ------------------------------------------------------------------
    # Volume registration and suspension
    # ------------------------------------------------------------------

    def register_volume(
        self,
        barcode: str,
        repair_id: str,
        custodian: str,
        *,
        suspended: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any]:
        barcode = _check_id(barcode, "barcode")
        repair_id = _check_id(repair_id, "repair_id")
        custodian = _check_id(custodian, "custodian")
        if not isinstance(suspended, bool):
            raise HandoverValidationError("suspended must be a boolean")
        if reason is not None and not isinstance(reason, str):
            raise HandoverValidationError("suspension reason must be a string or null")
        reason = reason.strip() or None if isinstance(reason, str) else reason

        with self._transaction():
            if self._load_volume(barcode) is not None:
                raise HandoverConflictError(
                    f"barcode {barcode!r} is already registered; barcodes are unique"
                )
            role = self._party_role(custodian)
            ts = now_iso()
            history: list[dict[str, Any]] = []
            if suspended:
                history.append(
                    {"at": ts, "action": "suspend", "by": custodian, "reason": reason}
                )
            record = {
                "schema": SCHEMA_VOLUME,
                "barcode": barcode,
                "repair_id": repair_id,
                "custodian": custodian,
                "custodian_role": role,
                "suspended": suspended,
                "suspension": {
                    "suspended": suspended,
                    "reason": reason if suspended else None,
                    "by": custodian if suspended else None,
                    "at": ts if suspended else None,
                    "history": history,
                },
                "location": {"package_id": None, "kind": None},
                "open_waybill_id": None,
                "custody_history": [
                    {
                        "at": ts,
                        "party": custodian,
                        "role": role,
                        "via": "register",
                        "waybill_id": None,
                        "receipt_op_id": None,
                        "note": "volume registered at the studio",
                    }
                ],
                "registered_at": ts,
                "updated_at": ts,
            }
            self._save(self._volume_path(barcode), record)
            return self.volume_status(barcode)

    def get_volume(self, barcode: str) -> dict[str, Any]:
        return self._require_volume(_check_id(barcode, "barcode"))

    def volume_status(self, barcode: str) -> dict[str, Any]:
        volume = self._require_volume(_check_id(barcode, "barcode"))
        return {
            "barcode": volume["barcode"],
            "repair_id": volume["repair_id"],
            "custodian": volume["custodian"],
            "custodian_role": volume.get("custodian_role", ROLE_OTHER),
            "suspended": bool(volume.get("suspended")),
            "suspension_reason": volume.get("suspension", {}).get("reason"),
            "suspended_by": volume.get("suspension", {}).get("by"),
            "suspended_at": volume.get("suspension", {}).get("at"),
            "package_id": volume.get("location", {}).get("package_id"),
            "package_kind": volume.get("location", {}).get("kind"),
            "open_waybill_id": volume.get("open_waybill_id"),
            "registered_at": volume.get("registered_at"),
            "updated_at": volume.get("updated_at"),
        }

    def list_volumes(
        self,
        *,
        repair_id: str | None = None,
        custodian: str | None = None,
        suspended: bool | None = None,
    ) -> list[dict[str, Any]]:
        if repair_id is not None:
            repair_id = _check_id(repair_id, "repair_id")
        if custodian is not None:
            custodian = _check_id(custodian, "custodian")
        result = []
        for name in list_json_names(self.disk, self.layout.handover_volumes):
            volume = json_load(self.disk, self.layout.handover_volumes / name)
            if repair_id is not None and volume.get("repair_id") != repair_id:
                continue
            if custodian is not None and volume.get("custodian") != custodian:
                continue
            if suspended is not None and bool(volume.get("suspended")) != suspended:
                continue
            result.append(self.volume_status(str(volume["barcode"])))
        result.sort(key=lambda item: item["barcode"])
        return result

    def set_suspension(
        self,
        barcode: str,
        suspended: bool,
        *,
        actor: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Suspend or clear the release hold on one volume.

        Only the volume's current custodian may change the flag; when ``actor``
        is omitted the current custodian is assumed (the local entry acts on
        their behalf).  The flag follows the volume across receipts and
        never alters the original QC acceptance conclusion.
        """
        barcode = _check_id(barcode, "barcode")
        if not isinstance(suspended, bool):
            raise HandoverValidationError("suspended must be a boolean")
        if reason is not None and not isinstance(reason, str):
            raise HandoverValidationError("reason must be a string or null")
        reason_text = reason.strip() if isinstance(reason, str) and reason.strip() else None
        if suspended and not reason_text:
            reason_text = "suspended by custodian"

        with self._transaction():
            volume = self._require_volume(barcode)
            effective_actor = _check_id(actor, "actor") if actor is not None else str(volume["custodian"])
            if effective_actor != volume.get("custodian"):
                raise HandoverStateError(
                    f"only the current custodian {volume.get('custodian')!r} may change "
                    f"suspension for {barcode!r}; actor {effective_actor!r} is not the custodian"
                )
            changed = bool(volume.get("suspended")) != suspended
            ts = now_iso()
            suspension = volume.setdefault("suspension", {})
            history = list(suspension.get("history", []))
            if changed:
                action = "suspend" if suspended else "resume"
                history.append(
                    {"at": ts, "action": action, "by": effective_actor, "reason": reason_text}
                )
                volume["suspended"] = suspended
                suspension.update(
                    {
                        "suspended": suspended,
                        "reason": reason_text if suspended else None,
                        "by": effective_actor if suspended else None,
                        "at": ts if suspended else None,
                        "resumed_by": effective_actor if not suspended else suspension.get("resumed_by"),
                        "resumed_at": ts if not suspended else suspension.get("resumed_at"),
                        "history": history,
                    }
                )
            else:
                suspension["history"] = history
            volume["updated_at"] = ts
            self._save(self._volume_path(barcode), volume)
            return {"volume": self.volume_status(barcode), "changed": changed}

    def suspend_volume(self, barcode: str, *, actor: str | None = None, reason: str | None = None) -> dict[str, Any]:
        return self.set_suspension(barcode, True, actor=actor, reason=reason)

    def resume_volume(self, barcode: str, *, actor: str | None = None, reason: str | None = None) -> dict[str, Any]:
        return self.set_suspension(barcode, False, actor=actor, reason=reason)

    # ------------------------------------------------------------------
    # Packages (inner boxes / outer boxes) and containment
    # ------------------------------------------------------------------

    def create_package(self, package_id: str, kind: str, *, custodian: str) -> dict[str, Any]:
        package_id = _check_id(package_id, "package_id")
        package_kind = normalize_package_kind(kind)
        custodian = _check_id(custodian, "custodian")
        with self._transaction():
            if self._load_package(package_id) is not None:
                raise HandoverConflictError(f"package {package_id!r} already exists; package ids are unique")
            ts = now_iso()
            record = {
                "schema": SCHEMA_PACKAGE,
                "package_id": package_id,
                "kind": package_kind,
                "custodian": custodian,
                "custodian_role": self._party_role(custodian),
                # open = contents may be edited; sealed = seal intact and frozen;
                # a broken seal returns the package to open (with seal_status broken).
                "state": "open",
                "seal_no": None,
                "seal_status": "none",  # none | sealed | broken
                "sealed_at": None,
                "sealed_by": None,
                "broken_at": None,
                "broken_by": None,
                "break_reason": None,
                "children": {"volumes": [], "inner_packages": []},
                "parent_package_id": None,
                "active_waybill_id": None,
                "created_at": ts,
                "updated_at": ts,
            }
            self._save(self._package_path(package_id), record)
            return self.package_view(package_id)

    def get_package(self, package_id: str) -> dict[str, Any]:
        return self._require_package(_check_id(package_id, "package_id"))

    def package_view(self, package_id: str) -> dict[str, Any]:
        package = self.get_package(package_id)
        return dict(package)

    def list_packages(
        self,
        *,
        kind: str | None = None,
        custodian: str | None = None,
        sealed: bool | None = None,
    ) -> list[dict[str, Any]]:
        kind_value = normalize_package_kind(kind) if kind is not None else None
        if custodian is not None:
            custodian = _check_id(custodian, "custodian")
        result = []
        for name in list_json_names(self.disk, self.layout.handover_packages):
            package = json_load(self.disk, self.layout.handover_packages / name)
            if kind_value is not None and package.get("kind") != kind_value:
                continue
            if custodian is not None and package.get("custodian") != custodian:
                continue
            if sealed is True and package.get("seal_status") != "sealed":
                continue
            if sealed is False and package.get("seal_status") == "sealed":
                continue
            result.append(dict(package))
        result.sort(key=lambda item: item["package_id"])
        return result

    def package_tree(self, package_id: str) -> dict[str, Any]:
        """Nested current containment tree with per-volume custody/suspension."""
        package = self.get_package(package_id)

        def render(pkg: dict[str, Any], depth: int = 0) -> dict[str, Any]:
            volumes = []
            for barcode in pkg["children"]["volumes"]:
                volume = self._require_volume(barcode)
                volumes.append(
                    {
                        "barcode": barcode,
                        "repair_id": volume["repair_id"],
                        "custodian": volume["custodian"],
                        "suspended": bool(volume.get("suspended")),
                        "open_waybill_id": volume.get("open_waybill_id"),
                    }
                )
            inners = []
            for inner_id in pkg["children"]["inner_packages"]:
                inner = self._require_package(inner_id)
                inners.append(render(inner, depth + 1))
            return {
                "package_id": pkg["package_id"],
                "kind": pkg["kind"],
                "state": pkg["state"],
                "seal": (
                    {
                        "seal_no": pkg["seal_no"],
                        "status": pkg["seal_status"],
                        "sealed_at": pkg.get("sealed_at"),
                        "broken_at": pkg.get("broken_at"),
                    }
                    if pkg.get("seal_no")
                    else None
                ),
                "custodian": pkg["custodian"],
                "custodian_role": pkg.get("custodian_role"),
                "parent_package_id": pkg.get("parent_package_id"),
                "active_waybill_id": pkg.get("active_waybill_id"),
                "volumes": volumes,
                "inner_packages": inners,
            }

        return render(package)

    def _require_editable(self, package: Mapping[str, Any], action: str) -> None:
        if package.get("state") != "open" or package.get("seal_status") == "sealed":
            raise HandoverStateError(
                f"package {package['package_id']!r} is sealed (seal {package.get('seal_no')!r}); "
                f"its contents cannot be {action} until the seal is reported broken"
            )

    def _require_package_held_by(self, package: Mapping[str, Any], custodian: str) -> None:
        if package.get("custodian") != custodian:
            raise HandoverStateError(
                f"package {package['package_id']!r} is held by {package.get('custodian')!r}, "
                f"not by {custodian!r}; only its current custodian can pack it"
            )

    def _waybill_is_open(self, waybill_id: str | None) -> bool:
        if not waybill_id:
            return False
        waybill = self._load_waybill(waybill_id)
        return waybill is not None and waybill.get("status") in ("in_transit", "partially_received")

    def _barcodes_accepted_on_waybill(self, waybill_id: str | None, barcodes: Sequence[str]) -> bool:
        if not waybill_id:
            return True
        waybill = self._load_waybill(waybill_id)
        if waybill is None:
            return True
        accepted = set(waybill.get("accepted_barcodes", []))
        return all(str(bc) in accepted for bc in barcodes)

    def add_volume_to_package(self, package_id: str, barcode: str, *, custodian: str) -> dict[str, Any]:
        package_id = _check_id(package_id, "package_id")
        barcode = _check_id(barcode, "barcode")
        custodian = _check_id(custodian, "custodian")
        with self._transaction():
            package = self._require_package(package_id)
            volume = self._require_volume(barcode)
            self._require_editable(package, "modified")
            self._require_package_held_by(package, custodian)
            if volume.get("custodian") != custodian:
                raise HandoverStateError(
                    f"volume {barcode!r} is held by {volume.get('custodian')!r}, not by {custodian!r}; "
                    "a custodian can only pack volumes they currently hold"
                )
            if volume.get("location", {}).get("package_id") is not None:
                raise HandoverConflictError(
                    f"volume {barcode!r} is already in package "
                    f"{volume['location']['package_id']!r}; each volume can be in at most one package"
                )
            if self._waybill_is_open(package.get("active_waybill_id")):
                raise HandoverStateError(
                    f"package {package_id!r} belongs to open waybill "
                    f"{package.get('active_waybill_id')!r}; contents are fixed to its manifest"
                )
            if barcode in package["children"]["volumes"]:
                raise HandoverConflictError(f"volume {barcode!r} is already in package {package_id!r}")
            ts = now_iso()
            package["children"]["volumes"].append(barcode)
            package["updated_at"] = ts
            volume["location"] = {"package_id": package_id, "kind": package["kind"]}
            volume["updated_at"] = ts
            self._save(self._package_path(package_id), package)
            self._save(self._volume_path(barcode), volume)
            return self.package_tree(package_id)

    def remove_volume_from_package(self, package_id: str, barcode: str, *, custodian: str) -> dict[str, Any]:
        package_id = _check_id(package_id, "package_id")
        barcode = _check_id(barcode, "barcode")
        custodian = _check_id(custodian, "custodian")
        with self._transaction():
            package = self._require_package(package_id)
            volume = self._require_volume(barcode)
            self._require_editable(package, "removed from")
            self._require_package_held_by(package, custodian)
            if barcode not in package["children"]["volumes"]:
                raise HandoverStateError(f"volume {barcode!r} is not directly in package {package_id!r}")
            wid = package.get("active_waybill_id")
            if self._waybill_is_open(wid) and not self._barcodes_accepted_on_waybill(wid, [barcode]):
                raise HandoverStateError(
                    f"volume {barcode!r} is still outstanding on open waybill {wid!r}; "
                    "only already-received volumes may be unpacked from that waybill's packages"
                )
            ts = now_iso()
            package["children"]["volumes"].remove(barcode)
            package["updated_at"] = ts
            volume["location"] = {"package_id": None, "kind": None}
            volume["updated_at"] = ts
            self._save(self._package_path(package_id), package)
            self._save(self._volume_path(barcode), volume)
            return self.package_tree(package_id)

    def add_inner_package(self, outer_id: str, inner_id: str, *, custodian: str) -> dict[str, Any]:
        outer_id = _check_id(outer_id, "outer_id")
        inner_id = _check_id(inner_id, "inner_id")
        custodian = _check_id(custodian, "custodian")
        if outer_id == inner_id:
            raise HandoverValidationError("a package cannot contain itself")
        with self._transaction():
            outer = self._require_package(outer_id)
            inner = self._require_package(inner_id)
            if outer["kind"] != KIND_OUTER:
                raise HandoverValidationError(
                    f"package {outer_id!r} is kind {outer['kind']!r}; only outer boxes (外箱) may contain inner boxes"
                )
            if inner["kind"] != KIND_INNER:
                raise HandoverValidationError(
                    f"package {inner_id!r} is kind {inner['kind']!r}; only inner boxes (内盒) can be placed in an outer"
                )
            self._require_editable(outer, "modified")
            self._require_package_held_by(outer, custodian)
            self._require_package_held_by(inner, custodian)
            if inner.get("parent_package_id") is not None:
                raise HandoverConflictError(
                    f"inner box {inner_id!r} is already inside outer {inner['parent_package_id']!r}; "
                    "each inner box can be in at most one package"
                )
            if self._waybill_is_open(outer.get("active_waybill_id")) or self._waybill_is_open(
                inner.get("active_waybill_id")
            ):
                raise HandoverStateError("a package on an open waybill cannot be repacked through the packing API")
            if inner_id in outer["children"]["inner_packages"]:
                raise HandoverConflictError(f"inner {inner_id!r} is already in outer {outer_id!r}")
            ts = now_iso()
            outer["children"]["inner_packages"].append(inner_id)
            outer["updated_at"] = ts
            inner["parent_package_id"] = outer_id
            inner["updated_at"] = ts
            self._save(self._package_path(outer_id), outer)
            self._save(self._package_path(inner_id), inner)
            return self.package_tree(outer_id)

    def remove_inner_package(self, outer_id: str, inner_id: str, *, custodian: str) -> dict[str, Any]:
        outer_id = _check_id(outer_id, "outer_id")
        inner_id = _check_id(inner_id, "inner_id")
        custodian = _check_id(custodian, "custodian")
        with self._transaction():
            outer = self._require_package(outer_id)
            inner = self._require_package(inner_id)
            self._require_editable(outer, "modified")
            self._require_package_held_by(outer, custodian)
            if inner_id not in outer["children"]["inner_packages"]:
                raise HandoverStateError(f"inner {inner_id!r} is not in outer {outer_id!r}")
            wid = outer.get("active_waybill_id")
            _, inner_barcodes = self._collect_subtree(inner)
            if self._waybill_is_open(wid) and not self._barcodes_accepted_on_waybill(wid, inner_barcodes):
                raise HandoverStateError(
                    f"inner {inner_id!r} still contains volumes outstanding on open waybill {wid!r}; "
                    "it cannot be removed from the manifest outer yet"
                )
            ts = now_iso()
            outer["children"]["inner_packages"].remove(inner_id)
            outer["updated_at"] = ts
            inner["parent_package_id"] = None
            inner["updated_at"] = ts
            self._save(self._package_path(outer_id), outer)
            self._save(self._package_path(inner_id), inner)
            return self.package_tree(outer_id)

    # ------------------------------------------------------------------
    # Seals
    # ------------------------------------------------------------------

    def _collect_subtree(self, root: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        """BFS over outer->inner edges; return live nodes and all barcodes."""
        nodes: list[dict[str, Any]] = []
        barcodes: list[str] = []
        queue: list[dict[str, Any]] = [dict(root)]
        seen: set[str] = set()
        while queue:
            package = queue.pop(0)
            pid = str(package["package_id"])
            if pid in seen:
                raise HandoverStateError(f"package containment cycle detected at {pid}")
            seen.add(pid)
            nodes.append(package)
            barcodes.extend(str(bc) for bc in package["children"]["volumes"])
            for inner_id in package["children"]["inner_packages"]:
                child = self._load_package(str(inner_id))
                if child is None:
                    raise HandoverStateError(
                        f"package {pid!r} references missing inner package {inner_id!r}"
                    )
                queue.append(child)
        return nodes, barcodes

    def seal_package(self, package_id: str, seal_no: str, *, operator: str) -> dict[str, Any]:
        package_id = _check_id(package_id, "package_id")
        seal_no = _check_id(seal_no, "seal_no")
        operator = (operator or "local-entry").strip() or "local-entry"
        with self._transaction():
            package = self._require_package(package_id)
            if self._load_seal(seal_no) is not None:
                raise HandoverConflictError(
                    f"seal number {seal_no!r} has already been used; every reseal must use a new number"
                )
            if package.get("seal_status") == "sealed" or package.get("state") != "open":
                raise HandoverStateError(
                    f"package {package_id!r} already carries intact seal {package.get('seal_no')!r}; "
                    "break it before resealing"
                )
            if self._waybill_is_open(package.get("active_waybill_id")):
                raise HandoverStateError(
                    f"package {package_id!r} is on open waybill {package.get('active_waybill_id')!r}; "
                    "its shipment seal cannot be replaced"
                )
            nodes, barcodes = self._collect_subtree(package)
            if not barcodes:
                raise HandoverValidationError(
                    f"package {package_id!r} is empty; a seal must cover at least one volume"
                )
            # Every seal number used anywhere in this tree must be unique
            # (the registry check above covers the new number; guard the rest).
            existing_seals = [n.get("seal_no") for n in nodes if n.get("seal_no")]
            if seal_no in existing_seals:
                raise HandoverConflictError(f"seal number {seal_no!r} already exists in this package tree")
            ts = now_iso()
            seal_record = {
                "schema": SCHEMA_SEAL,
                "seal_no": seal_no,
                "package_id": package_id,
                "package_kind": package["kind"],
                "status": "sealed",
                "issued_at": ts,
                "issued_by": operator[:64],
                "broken_at": None,
                "broken_by": None,
                "break_reason": None,
                "waybill_id": None,
                "covers_barcodes": sorted(set(barcodes)),
            }
            package["seal_no"] = seal_no
            package["seal_status"] = "sealed"
            package["state"] = "sealed"
            package["sealed_at"] = ts
            package["sealed_by"] = operator[:64]
            package["broken_at"] = None
            package["broken_by"] = None
            package["break_reason"] = None
            package["updated_at"] = ts
            self._save(self._seal_path(seal_no), seal_record)
            self._save(self._package_path(package_id), package)
            return {"seal": seal_record, "package": self.package_view(package_id)}

    def _find_waybill_for_seal(self, seal_no: str) -> dict[str, Any] | None:
        for name in list_json_names(self.disk, self.layout.handover_waybills):
            waybill = json_load(self.disk, self.layout.handover_waybills / name)
            if any(item.get("seal_no") == seal_no for item in waybill.get("seals", [])):
                return waybill
        return None

    def report_seal_broken(
        self,
        *,
        seal_no: str | None = None,
        package_id: str | None = None,
        waybill_id: str | None = None,
        operator: str = "local-entry",
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Register a seal break (拆封登记).

        The break never changes any volume's custodian.  When ``waybill_id``
        is given the seal must be one recorded on that waybill and the break
        is appended to the waybill's audit events (this is the receiver's
        scan workflow).  Without a waybill the call is the sender-side
        pre-shipment break that makes the package editable for repacking.
        """
        operator = (operator or "local-entry").strip() or "local-entry"
        reason_text = reason.strip() if isinstance(reason, str) and reason.strip() else None
        if seal_no is not None:
            seal_no = _check_id(seal_no, "seal_no")
        if package_id is not None:
            package_id = _check_id(package_id, "package_id")
        if waybill_id is not None:
            waybill_id = _check_id(waybill_id, "waybill_id")
        if not seal_no and not package_id:
            raise HandoverValidationError("report_seal_broken requires seal_no or package_id")

        with self._transaction():
            if seal_no is None:
                target_package = self._require_package(package_id or "")
                seal_no = target_package.get("seal_no")
                if not seal_no:
                    raise HandoverStateError(
                        f"package {package_id!r} has no seal; there is nothing to break"
                    )
            seal_record = self._load_seal(seal_no)
            if seal_record is None:
                raise HandoverNotFoundError(f"seal {seal_no!r} is not registered")
            pid = str(seal_record["package_id"])
            package = self._require_package(pid)
            if package_id is not None and package_id != pid:
                raise HandoverValidationError(
                    f"seal {seal_no!r} belongs to package {pid!r}, not {package_id!r}"
                )

            # Idempotent repeat of an already-registered break.
            if seal_record.get("status") == "broken" or package.get("seal_status") == "broken":
                waybill = self._load_waybill(waybill_id) if waybill_id else self._find_waybill_for_seal(seal_no)
                event = None
                if waybill is not None:
                    event = next(
                        (e for e in waybill.get("seal_events", []) if e.get("seal_no") == seal_no),
                        None,
                    )
                return {
                    "ok": True,
                    "idempotent_replay": True,
                    "seal_no": seal_no,
                    "package_id": pid,
                    "waybill_id": waybill["waybill_id"] if waybill else None,
                    "event": event,
                }

            waybill = None
            if waybill_id is not None:
                waybill = self._require_waybill(waybill_id)
                seal_index = {item.get("seal_no"): item for item in waybill.get("seals", [])}
                if seal_no not in seal_index:
                    raise HandoverRejectionError(
                        f"seal {seal_no!r} is not recorded on waybill {waybill_id!r}",
                        [
                            {
                                "code": CODE_WRONG_SEAL,
                                "message": f"封签 {seal_no} 不属于运单 {waybill_id}",
                                "seal_no": seal_no,
                                "waybill_id": waybill_id,
                            }
                        ],
                    )
                node = seal_index[seal_no]
                if node.get("package_id") != pid:
                    raise HandoverRejectionError(
                        f"seal {seal_no!r} maps to package {node.get('package_id')!r} on the waybill, "
                        f"but the seal registry says {pid!r}",
                        [
                            {
                                "code": CODE_WRONG_SEAL,
                                "message": "封签与运单包装不匹配",
                                "seal_no": seal_no,
                                "waybill_id": waybill_id,
                            }
                        ],
                    )
            else:
                waybill = self._find_waybill_for_seal(seal_no)
                if waybill is not None and waybill_id is None:
                    waybill_id = str(waybill["waybill_id"])

            ts = now_iso()
            event = {
                "seq": len(waybill.get("seal_events", [])) + 1 if waybill else 0,
                "event": "seal_broken",
                "at": ts,
                "package_id": pid,
                "seal_no": seal_no,
                "operator": operator[:64],
                "reason": reason_text,
            }
            seal_record["status"] = "broken"
            seal_record["broken_at"] = ts
            seal_record["broken_by"] = operator[:64]
            seal_record["break_reason"] = reason_text
            self._save(self._seal_path(seal_no), seal_record)

            package["seal_status"] = "broken"
            package["state"] = "open"
            package["broken_at"] = ts
            package["broken_by"] = operator[:64]
            package["break_reason"] = reason_text
            package["updated_at"] = ts
            self._save(self._package_path(pid), package)

            if waybill is not None:
                waybill.setdefault("seal_events", []).append(event)
                waybill["updated_at"] = ts
                self._save(self._waybill_path(str(waybill["waybill_id"])), waybill)

            return {
                "ok": True,
                "idempotent_replay": False,
                "seal_no": seal_no,
                "package_id": pid,
                "waybill_id": waybill_id,
                "event": event,
                "custody_changed": False,
            }

    def unseal_package(
        self, package_id: str, *, operator: str, reason: str | None = None
    ) -> dict[str, Any]:
        """Sender-side break before re-packing (交运前可拆封重新装箱)."""
        package = self._require_package(_check_id(package_id, "package_id"))
        if not package.get("seal_no"):
            raise HandoverStateError(f"package {package_id!r} has no seal")
        return self.report_seal_broken(
            seal_no=package["seal_no"], package_id=package_id, operator=operator, reason=reason
        )

    # ------------------------------------------------------------------
    # Shipment (交运)
    # ------------------------------------------------------------------

    def _build_waybill_snapshot(
        self,
        request: ShipmentRequest,
        roots: list[dict[str, Any]],
        resolved_acceptances: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        nodes: list[dict[str, Any]] = []
        seals: list[dict[str, Any]] = []
        volume_rows: list[dict[str, Any]] = []
        all_barcodes: set[str] = set()

        for root in roots:
            tree_nodes, subtree_barcodes = self._collect_subtree(root)
            # subtree barcodes per node for the receipt eligibility rules.
            subtree_map: dict[str, list[str]] = {}
            for node in tree_nodes:
                _, node_barcodes = self._collect_subtree(node)
                subtree_map[str(node["package_id"])] = sorted(set(node_barcodes))
            for node in tree_nodes:
                pid = str(node["package_id"])
                parent_id = node.get("parent_package_id")
                # parent linkage from the live graph (only inner boxes have a parent).
                parent = node.get("parent_package_id")
                snapshot_node = {
                    "package_id": pid,
                    "kind": node["kind"],
                    "parent_package_id": parent,
                    "custodian_at_ship": node.get("custodian"),
                    "seal_no": node.get("seal_no"),
                    "seal_state_at_ship": node.get("seal_status", "none"),
                    "sealed_at": node.get("sealed_at"),
                    "direct_volume_barcodes": list(node["children"]["volumes"]),
                    "inner_package_ids": list(node["children"]["inner_packages"]),
                    "subtree_barcodes": subtree_map[pid],
                }
                nodes.append(snapshot_node)
                if node.get("seal_no"):
                    seals.append(
                        {
                            "seal_no": node["seal_no"],
                            "package_id": pid,
                            "package_kind": node["kind"],
                            "intact_at_ship": node.get("seal_status") == "sealed",
                        }
                    )
                for barcode in node["children"]["volumes"]:
                    all_barcodes.add(str(barcode))
            for barcode in sorted(set(subtree_barcodes)):
                acc = resolved_acceptances[barcode]
                volume_rows.append(
                    {
                        "barcode": barcode,
                        "repair_id": acc["repair_id"],
                        "acceptance_id": acc["acceptance_id"],
                        "acceptance_order_id": acc.get("order_id"),
                        "acceptance_status": acc.get("status", "issued"),
                        "suspended_at_ship": False,
                    }
                )

        # Stable, deterministic ordering for the frozen manifest.
        nodes.sort(key=lambda n: (n["parent_package_id"] is not None, n["package_id"]))
        seals.sort(key=lambda s: s["seal_no"])
        volume_rows.sort(key=lambda row: row["barcode"])
        barcodes = sorted(all_barcodes)
        ts = now_iso()
        return {
            "schema": SCHEMA_WAYBILL,
            "waybill_id": request.operation_id,
            "operation_id": request.operation_id,
            "kind": "shipment",
            "status": "in_transit",
            "sender": request.sender,
            "sender_role": self._party_role(request.sender),
            "carrier": request.carrier,
            "carrier_role": self._party_role(request.carrier),
            "receiver": request.receiver,
            "receiver_role": self._party_role(request.receiver),
            "operator": request.operator,
            "shipped_at": ts,
            "updated_at": ts,
            "top_level_package_ids": list(request.packages),
            "packages": nodes,
            "seals": seals,
            "volumes": volume_rows,
            "barcodes": barcodes,
            "accepted_barcodes": [],
            "outstanding_barcodes": list(barcodes),
            "seal_events": [],
            "receipts": [],
            "fingerprint": request.fingerprint(),
        }

    def _ship_result_from_waybill(self, waybill: Mapping[str, Any], *, replay: bool) -> dict[str, Any]:
        return {
            "ok": True,
            "operation_id": waybill["waybill_id"],
            "waybill_id": waybill["waybill_id"],
            "status": waybill["status"],
            "sender": waybill["sender"],
            "carrier": waybill["carrier"],
            "receiver": waybill["receiver"],
            "top_level_package_ids": list(waybill["top_level_package_ids"]),
            "package_node_count": len(waybill["packages"]),
            "seal_count": len(waybill["seals"]),
            "barcode_count": len(waybill["barcodes"]),
            "barcodes": list(waybill["barcodes"]),
            "volume_acceptances": [
                {"barcode": row["barcode"], "acceptance_id": row["acceptance_id"]}
                for row in waybill["volumes"]
            ],
            "shipped_at": waybill["shipped_at"],
            "idempotent_replay": replay,
        }

    def ship(self, request: ShipmentRequest | Mapping[str, Any]) -> dict[str, Any]:
        req = ShipmentRequest.coerce(request)
        fp = req.fingerprint()

        with self._recall_transaction():
            # The material ledger is read under the same critical section as
            # the custody commit (see _recall_transaction).
            material_ledger = self.station.materials._load_ledger()
            existing_op = self._load_operation(req.operation_id)
            if existing_op is not None:
                if existing_op.get("kind") != "shipment":
                    raise HandoverConflictError(
                        f"operation id {req.operation_id!r} was already used for a receipt operation"
                    )
                if existing_op.get("fingerprint") == fp:
                    result = dict(existing_op.get("result", {}))
                    result["idempotent_replay"] = True
                    return result
                raise HandoverConflictError(
                    f"operation id {req.operation_id!r} was already used with different content "
                    "(same operation number with changed request is rejected)"
                )

            # Crash-convergence: the waybill ticket is the shipment id and may
            # exist even if the operation ledger record was not written yet.
            existing_waybill = self._load_waybill(req.operation_id)
            if existing_waybill is not None and existing_waybill.get("kind") == "shipment":
                result = self._ship_result_from_waybill(existing_waybill, replay=True)
                self._save(
                    self._operation_path(req.operation_id),
                    {
                        "schema": SCHEMA_OPERATION,
                        "operation_id": req.operation_id,
                        "kind": "shipment",
                        "waybill_id": req.operation_id,
                        "fingerprint": fp,
                        "request": req.to_dict(),
                        "status": "committed",
                        "created_at": existing_waybill.get("shipped_at"),
                        "committed_at": now_iso(),
                        "result": {**result, "idempotent_replay": False},
                        "recovered": True,
                    },
                )
                return result

            reasons: list[dict[str, Any]] = []

            # Role sanity for registered parties (unregistered ids are still
            # accepted as local simulated party names).
            carrier_party = self._load_party(req.carrier)
            if carrier_party is not None and carrier_party.get("role") != ROLE_CARRIER:
                reasons.append(
                    {
                        "code": "bad_party_role",
                        "message": f"carrier {req.carrier!r} is registered as {carrier_party.get('role')!r}, not carrier",
                        "party_id": req.carrier,
                    }
                )
            receiver_party = self._load_party(req.receiver)
            if receiver_party is not None and receiver_party.get("role") != ROLE_LIBRARY:
                reasons.append(
                    {
                        "code": "bad_party_role",
                        "message": f"receiver {req.receiver!r} is registered as {receiver_party.get('role')!r}, not library",
                        "party_id": req.receiver,
                    }
                )

            # Load and independently verify the requested top-level packages.
            roots: list[dict[str, Any]] = []
            root_subtree_ids: list[set[str]] = []
            for package_id in req.packages:
                package = self._load_package(package_id)
                if package is None:
                    reasons.append(
                        {"code": "unknown_package", "message": f"package {package_id!r} does not exist",
                         "package_id": package_id}
                    )
                    continue
                roots.append(package)
                nodes, _ = self._collect_subtree(package)
                root_subtree_ids.append({str(n["package_id"]) for n in nodes})
                if package.get("seal_status") != "sealed" or package.get("state") != "sealed" or not package.get("seal_no"):
                    reasons.append(
                        {
                            "code": "package_not_sealed",
                            "message": f"shipped package {package_id!r} must be sealed with an intact seal "
                            f"(state={package.get('state')}, seal={package.get('seal_no')}, "
                            f"seal_status={package.get('seal_status')})",
                            "package_id": package_id,
                        }
                    )

            # Requested packages must be independent (no containment overlap).
            for i in range(len(root_subtree_ids)):
                for j in range(i + 1, len(root_subtree_ids)):
                    overlap = root_subtree_ids[i] & root_subtree_ids[j]
                    if overlap:
                        reasons.append(
                            {
                                "code": CODE_PACKAGE_OVERLAP,
                                "message": f"packages {req.packages[i]!r} and {req.packages[j]!r} overlap at "
                                f"{sorted(overlap)}; each volume/inner box belongs to one package only",
                                "packages": [req.packages[i], req.packages[j]],
                                "overlap": sorted(overlap),
                            }
                        )

            # Collect every barcode in the shipped trees.
            shipped_barcodes: set[str] = set()
            tree_nodes_all: list[dict[str, Any]] = []
            for root in roots:
                nodes, barcodes = self._collect_subtree(root)
                tree_nodes_all.extend(nodes)
                shipped_barcodes.update(barcodes)
            if not shipped_barcodes:
                reasons.append(
                    {"code": "empty_shipment", "message": "the selected packages contain no volumes"}
                )

            # Acceptance mapping must cover exactly the shipped barcodes.
            mapped = set(req.volume_acceptances)
            missing = sorted(shipped_barcodes - mapped)
            extra = sorted(mapped - shipped_barcodes)
            for barcode in missing:
                reasons.append(
                    {"code": CODE_MISSING_ACCEPTANCE,
                     "message": f"volume {barcode!r} needs a released QC acceptance id for this shipment",
                     "barcode": barcode}
                )
            for barcode in extra:
                reasons.append(
                    {"code": CODE_EXTRA_ACCEPTANCE,
                     "message": f"acceptance mapping references {barcode!r} which is not in the shipped packages",
                     "barcode": barcode}
                )

            resolved_acceptances: dict[str, dict[str, Any]] = {}
            for barcode in sorted(shipped_barcodes & mapped):
                acceptance_id = req.volume_acceptances[barcode]
                volume = self._load_volume(barcode)
                if volume is None:
                    reasons.append(
                        {"code": "unknown_barcode", "message": f"barcode {barcode!r} is not registered",
                         "barcode": barcode}
                    )
                    continue
                try:
                    acceptance = self.station.qc.get_acceptance(acceptance_id)
                    order = self.station.qc.get_order(str(acceptance.get("order_id")))
                except QcNotFoundError as exc:
                    reasons.append(
                        {
                            "code": CODE_UNKNOWN_ACCEPTANCE,
                            "message": f"acceptance {acceptance_id!r} does not exist: {exc}",
                            "barcode": barcode, "acceptance_id": acceptance_id,
                        }
                    )
                    continue
                except QcError as exc:
                    reasons.append(
                        {
                            "code": CODE_UNKNOWN_ACCEPTANCE,
                            "message": f"acceptance {acceptance_id!r} cannot be read: {exc}",
                            "barcode": barcode, "acceptance_id": acceptance_id,
                        }
                    )
                    continue
                if acceptance.get("status") != "issued" or order.get("status") != "released":
                    reasons.append(
                        {
                            "code": CODE_ACCEPTANCE_NOT_RELEASED,
                            "message": f"acceptance {acceptance_id!r} is not a formally released QC acceptance",
                            "barcode": barcode, "acceptance_id": acceptance_id,
                        }
                    )
                if str(acceptance.get("repair_id")) != str(volume["repair_id"]):
                    reasons.append(
                        {
                            "code": CODE_ACCEPTANCE_REPAIR_MISMATCH,
                            "message": f"acceptance {acceptance_id!r} belongs to repair "
                            f"{acceptance.get('repair_id')!r} but volume {barcode!r} is registered to "
                            f"{volume['repair_id']!r}",
                            "barcode": barcode,
                            "acceptance_id": acceptance_id,
                            "volume_repair_id": volume["repair_id"],
                            "acceptance_repair_id": acceptance.get("repair_id"),
                        }
                    )
                resolved_acceptances[barcode] = {
                    "acceptance_id": acceptance_id,
                    "order_id": acceptance.get("order_id"),
                    "repair_id": acceptance.get("repair_id"),
                    "status": acceptance.get("status"),
                }

                # Per-volume shipment gates: still held by sender, not suspended,
                # and not already committed to an open shipment.
                if volume.get("custodian") != req.sender:
                    reasons.append(
                        {
                            "code": CODE_NOT_HELD_BY_SENDER,
                            "message": f"volume {barcode!r} is currently held by {volume.get('custodian')!r}, "
                            f"not by sender {req.sender!r}",
                            "barcode": barcode,
                            "current_custodian": volume.get("custodian"),
                            "sender": req.sender,
                        }
                    )
                if bool(volume.get("suspended")):
                    reasons.append(
                        {
                            "code": CODE_SUSPENDED,
                            "message": f"volume {barcode!r} is under a release suspension "
                            f"({volume.get('suspension', {}).get('reason') or 'no reason'}); it cannot be shipped",
                            "barcode": barcode,
                            "suspension_reason": volume.get("suspension", {}).get("reason"),
                        }
                    )
                open_wid = volume.get("open_waybill_id")
                if open_wid:
                    reasons.append(
                        {
                            "code": CODE_ALREADY_ON_SHIPMENT,
                            "message": f"volume {barcode!r} is already on open waybill {open_wid!r}; "
                            "a volume cannot belong to two un-received shipments",
                            "barcode": barcode,
                            "waybill_id": open_wid,
                        }
                    )

            # All package nodes in the trees must be held by the sender and the
            # tree seals must be intact where present.
            for node in tree_nodes_all:
                if node.get("custodian") != req.sender:
                    reasons.append(
                        {
                            "code": CODE_CUSTODY_MISMATCH,
                            "message": f"package {node['package_id']!r} is held by {node.get('custodian')!r}, "
                            f"not by sender {req.sender!r}",
                            "package_id": node["package_id"],
                            "current_custodian": node.get("custodian"),
                        }
                    )
                if node.get("seal_no") and node.get("seal_status") == "sealed":
                    seal_record = self._load_seal(str(node["seal_no"]))
                    if seal_record is None or seal_record.get("status") != "sealed":
                        reasons.append(
                            {
                                "code": "seal_registry_mismatch",
                                "message": f"seal {node['seal_no']!r} on package {node['package_id']!r} "
                                "is not intact in the seal registry",
                                "seal_no": node["seal_no"],
                                "package_id": node["package_id"],
                            }
                        )

            # Recall gate: none of the volumes may still carry an
            # unconfirmed hit under any open recall.  The rejection names both
            # the barcode and every blocking recall id in one batch.
            for barcode in sorted(shipped_barcodes):
                blockers = self.station.materials._blockers_from_ledger(
                    material_ledger, barcode
                )
                for blocker in blockers:
                    reasons.append(
                        {
                            "code": CODE_RECALL_PENDING,
                            "message": f"volume {barcode!r} has an unconfirmed recall hit "
                            f"for recall {blocker['recall_id']!r} (batch {blocker['batch_id']!r}); "
                            "confirm its disposition before shipping again",
                            "barcode": barcode,
                            "recall_id": blocker["recall_id"],
                            "recalled_batch_id": blocker["batch_id"],
                            "hits": blocker["hits"],
                            "recall_ids": sorted(
                                b["recall_id"]
                                for b in blockers
                            ),
                        }
                    )

            if reasons:
                raise HandoverRejectionError(
                    f"shipment {req.operation_id!r} rejected with {len(reasons)} problem(s); "
                    "nothing was changed",
                    reasons,
                )

            # ---- Commit: build the frozen waybill and move custody -------
            waybill = self._build_waybill_snapshot(req, roots, resolved_acceptances)
            ts = now_iso()
            self._save(self._waybill_path(req.operation_id), waybill)

            for barcode in waybill["barcodes"]:
                volume = self._require_volume(barcode)
                volume["custodian"] = req.carrier
                volume["custodian_role"] = str(waybill["carrier_role"])
                volume["open_waybill_id"] = req.operation_id
                volume.setdefault("custody_history", []).append(
                    {
                        "at": ts,
                        "party": req.carrier,
                        "role": waybill["carrier_role"],
                        "via": "shipment",
                        "waybill_id": req.operation_id,
                        "receipt_op_id": None,
                        "note": f"handed over by {req.sender}",
                    }
                )
                volume["updated_at"] = ts
                self._save(self._volume_path(barcode), volume)

            for node in waybill["packages"]:
                package = self._require_package(str(node["package_id"]))
                package["custodian"] = req.carrier
                package["custodian_role"] = str(waybill["carrier_role"])
                package["active_waybill_id"] = req.operation_id
                package["updated_at"] = ts
                self._save(self._package_path(str(node["package_id"])), package)
                if node.get("seal_no"):
                    seal_record = self._load_seal(str(node["seal_no"]))
                    if seal_record is not None:
                        seal_record["waybill_id"] = req.operation_id
                        self._save(self._seal_path(str(node["seal_no"])), seal_record)

            result = self._ship_result_from_waybill(waybill, replay=False)
            self._save(
                self._operation_path(req.operation_id),
                {
                    "schema": SCHEMA_OPERATION,
                    "operation_id": req.operation_id,
                    "kind": "shipment",
                    "waybill_id": req.operation_id,
                    "fingerprint": fp,
                    "request": req.to_dict(),
                    "status": "committed",
                    "created_at": ts,
                    "committed_at": ts,
                    "result": result,
                },
            )
            return result

    # ------------------------------------------------------------------
    # Receipt / 点收
    # ------------------------------------------------------------------

    def receive(self, request: ReceiptRequest | Mapping[str, Any]) -> dict[str, Any]:
        req = ReceiptRequest.coerce(request)
        fp = req.fingerprint()

        with self._transaction():
            existing_op = self._load_operation(req.operation_id)
            if existing_op is not None:
                if existing_op.get("kind") != "receipt":
                    raise HandoverConflictError(
                        f"operation id {req.operation_id!r} was already used for a shipment operation"
                    )
                if existing_op.get("fingerprint") == fp:
                    result = dict(existing_op.get("result", {}))
                    result["idempotent_replay"] = True
                    return result
                raise HandoverConflictError(
                    f"receipt operation {req.operation_id!r} was already used with different content "
                    "(same operation number with changed scans is rejected)"
                )

            waybill = self._load_waybill(req.waybill_id)
            if waybill is None:
                raise HandoverRejectionError(
                    f"waybill {req.waybill_id!r} does not exist",
                    [
                        {
                            "code": CODE_WRONG_WAYBILL,
                            "message": f"运单 {req.waybill_id} 不存在（错单）",
                            "waybill_id": req.waybill_id,
                        }
                    ],
                )
            if waybill.get("kind") != "shipment":
                raise HandoverRejectionError(
                    f"{req.waybill_id!r} is not a shipment waybill",
                    [{"code": CODE_WRONG_WAYBILL, "waybill_id": req.waybill_id}],
                )

            nodes_by_id = {str(n["package_id"]): n for n in waybill.get("packages", [])}
            seal_to_node = {
                str(n["seal_no"]): n for n in waybill.get("packages", []) if n.get("seal_no")
            }
            barcode_direct_node: dict[str, str] = {}
            for node in waybill["packages"]:
                for barcode in node.get("direct_volume_barcodes", []):
                    barcode_direct_node[str(barcode)] = str(node["package_id"])
            manifest_barcodes = set(waybill.get("barcodes", []))
            already_received = set(waybill.get("accepted_barcodes", []))
            broken_seals = {
                str(event.get("seal_no"))
                for event in waybill.get("seal_events", [])
                if event.get("event") == "seal_broken" and event.get("seal_no")
            }

            reasons: list[dict[str, Any]] = []
            planned_scope: dict[str, int] = {}  # barcode -> first scan index
            package_targets: list[dict[str, Any]] = []
            ordered_received: list[str] = []

            def add_scope(barcodes: Sequence[str], scan_index: int) -> None:
                for barcode in barcodes:
                    bc = str(barcode)
                    if bc in planned_scope and planned_scope[bc] != scan_index:
                        reasons.append(
                            {
                                "code": CODE_BATCH_OVERLAP,
                                "message": f"barcode {bc!r} is covered by more than one scan in this receipt batch",
                                "barcode": bc,
                            }
                        )
                    if bc not in planned_scope:
                        planned_scope[bc] = scan_index
                        ordered_received.append(bc)

            for index, scan in enumerate(req.scans):
                if scan.scan_type == SCAN_PACKAGE:
                    node = None
                    scanned_seal = scan.seal_no
                    if scan.seal_no is not None:
                        node = seal_to_node.get(scan.seal_no)
                        if node is None:
                            # Maybe the seal exists globally but belongs elsewhere.
                            global_seal = self._load_seal(scan.seal_no)
                            belongs = global_seal.get("waybill_id") if global_seal else None
                            reasons.append(
                                {
                                    "code": CODE_WRONG_SEAL,
                                    "message": f"封签 {scan.seal_no!r} is not recorded on waybill "
                                    f"{req.waybill_id!r}（错封签）"
                                    + (f"; it belongs to waybill {belongs!r}" if belongs else ""),
                                    "seal_no": scan.seal_no,
                                    "waybill_id": req.waybill_id,
                                    "belongs_to_waybill": belongs,
                                }
                            )
                    if scan.package_id is not None:
                        pkg_node = nodes_by_id.get(scan.package_id)
                        if pkg_node is None:
                            reasons.append(
                                {
                                    "code": CODE_PACKAGE_NOT_ON_WAYBILL,
                                    "message": f"package {scan.package_id!r} is not on waybill {req.waybill_id!r}",
                                    "package_id": scan.package_id,
                                    "waybill_id": req.waybill_id,
                                }
                            )
                        elif node is None:
                            node = pkg_node
                            scanned_seal = scan.seal_no or pkg_node.get("seal_no")
                        elif scan.seal_no is not None and pkg_node["package_id"] != node["package_id"]:
                            reasons.append(
                                {
                                    "code": CODE_WRONG_SEAL,
                                    "message": f"seal {scan.seal_no!r} belongs to package "
                                    f"{node['package_id']!r} but package scan names {scan.package_id!r}",
                                    "seal_no": scan.seal_no,
                                    "package_id": scan.package_id,
                                }
                            )
                    if node is None:
                        continue

                    pid = str(node["package_id"])
                    seal_no = scanned_seal or node.get("seal_no")
                    if not seal_no:
                        reasons.append(
                            {
                                "code": CODE_NO_SEAL,
                                "message": f"package {pid!r} was shipped without a seal; it cannot be "
                                "whole-seal received - break/open it and scan volumes or sealed inner boxes",
                                "package_id": pid,
                            }
                        )
                        continue

                    scope = [str(b) for b in node.get("subtree_barcodes", [])]

                    # Duplicate / partial receipt takes priority: a child box
                    # scanned after its outer was whole-received is a repeat of
                    # already-transferred scope, not an exposure problem.
                    overlap_done = sorted(set(scope) & already_received)
                    if overlap_done:
                        if set(scope) <= already_received:
                            code = CODE_DUPLICATE_RECEIPT
                            message = f"package {pid!r} was already received on waybill {req.waybill_id!r} (重复点收)"
                        else:
                            code = CODE_PACKAGE_PARTIALLY_RECEIVED
                            message = f"package {pid!r} was already partially received; whole-package receipt is no longer allowed"
                        reasons.append(
                            {
                                "code": code,
                                "message": message,
                                "package_id": pid,
                                "seal_no": seal_no,
                                "received_barcodes": overlap_done,
                            }
                        )
                        continue

                    # The scanned seal must be the intact shipment seal.
                    live_package = self._load_package(pid)
                    seal_intact = (
                        node.get("seal_state_at_ship") == "sealed"
                        and live_package is not None
                        and live_package.get("seal_no") == seal_no
                        and live_package.get("seal_status") == "sealed"
                        and seal_no not in broken_seals
                    )
                    if not seal_intact:
                        reasons.append(
                            {
                                "code": CODE_SEAL_BROKEN,
                                "message": f"package {pid!r} seal {seal_no!r} is already broken or replaced; "
                                "register the break and receive exposed inner boxes/volumes",
                                "package_id": pid,
                                "seal_no": seal_no,
                            }
                        )
                        continue

                    # Ancestor exposure gate: every sealed ancestor of the
                    # target (NOT the target itself - its own intact seal is
                    # exactly what this whole-package scan presents) must have
                    # a registered break.
                    parent_node = (
                        nodes_by_id.get(str(node.get("parent_package_id")))
                        if node.get("parent_package_id")
                        else None
                    )
                    blocked_by = self._first_unbroken_sealed_ancestor(parent_node, nodes_by_id, broken_seals)
                    if blocked_by is not None:
                        reasons.append(
                            {
                                "code": CODE_NOT_EXPOSED,
                                "message": f"package {pid!r} is inside still-sealed ancestor package "
                                f"{blocked_by['package_id']!r} (seal {blocked_by['seal_no']!r}); "
                                "register that seal break first, or whole-receive the outer package",
                                "package_id": pid,
                                "blocked_by_package": blocked_by["package_id"],
                                "blocked_by_seal": blocked_by["seal_no"],
                            }
                        )
                        continue

                    # Defense-in-depth custody check for the whole scope.
                    for barcode in scope:
                        volume = self._load_volume(barcode)
                        if volume is None or volume.get("open_waybill_id") != req.waybill_id:
                            reasons.append(
                                {
                                    "code": CODE_CUSTODY_MISMATCH,
                                    "message": f"volume {barcode!r} is no longer on waybill {req.waybill_id!r}",
                                    "barcode": barcode,
                                }
                            )
                        elif volume.get("custodian") != waybill.get("carrier"):
                            reasons.append(
                                {
                                    "code": CODE_CUSTODY_MISMATCH,
                                    "message": f"volume {barcode!r} custodian is {volume.get('custodian')!r}, "
                                    f"expected carrier {waybill.get('carrier')!r}",
                                    "barcode": barcode,
                                }
                            )

                    package_targets.append(
                        {
                            "scan_index": index,
                            "scan_type": SCAN_PACKAGE,
                            "package_id": pid,
                            "seal_no": seal_no,
                            "scope_barcodes": scope,
                        }
                    )
                    add_scope(scope, index)

                else:  # volume scan
                    barcode = str(scan.barcode)
                    if barcode not in manifest_barcodes:
                        reasons.append(
                            {
                                "code": CODE_BARCODE_NOT_ON_WAYBILL,
                                "message": f"barcode {barcode!r} is not on waybill {req.waybill_id!r}（错单/错扫）",
                                "barcode": barcode,
                                "waybill_id": req.waybill_id,
                            }
                        )
                        continue
                    if barcode in already_received:
                        reasons.append(
                            {
                                "code": CODE_DUPLICATE_RECEIPT,
                                "message": f"barcode {barcode!r} was already received on waybill "
                                f"{req.waybill_id!r}（重复点收）",
                                "barcode": barcode,
                                "waybill_id": req.waybill_id,
                            }
                        )
                        continue
                    direct_pid = barcode_direct_node.get(barcode)
                    direct_node = nodes_by_id.get(direct_pid or "")
                    blocked_by = self._first_unbroken_sealed_path(
                        direct_node, nodes_by_id, broken_seals
                    )
                    if blocked_by is not None:
                        reasons.append(
                            {
                                "code": CODE_NOT_EXPOSED,
                                "message": f"volume {barcode!r} is inside unopened package "
                                f"{blocked_by['package_id']!r} (seal {blocked_by['seal_no']!r}); "
                                "single-volume scan from a still-sealed package is rejected; "
                                "register the break or whole-receive the sealed package",
                                "barcode": barcode,
                                "blocked_by_package": blocked_by["package_id"],
                                "blocked_by_seal": blocked_by["seal_no"],
                            }
                        )
                        continue
                    volume = self._load_volume(barcode)
                    if volume is None or volume.get("open_waybill_id") != req.waybill_id:
                        reasons.append(
                            {
                                "code": CODE_CUSTODY_MISMATCH,
                                "message": f"volume {barcode!r} is no longer on waybill {req.waybill_id!r}",
                                "barcode": barcode,
                            }
                        )
                        continue
                    if volume.get("custodian") != waybill.get("carrier"):
                        reasons.append(
                            {
                                "code": CODE_CUSTODY_MISMATCH,
                                "message": f"volume {barcode!r} custodian is {volume.get('custodian')!r}, "
                                f"expected carrier {waybill.get('carrier')!r}",
                                "barcode": barcode,
                            }
                        )
                        continue
                    add_scope([barcode], index)

            if reasons:
                raise HandoverRejectionError(
                    f"receipt {req.operation_id!r} rejected with {len(reasons)} problem(s); "
                    "no receipt was recorded and no custody changed",
                    reasons,
                )

            # ---- Commit the atomic receipt scope ------------------------
            ts = now_iso()
            received_barcodes = list(ordered_received)
            receiver = str(waybill["receiver"])
            receiver_role = str(waybill.get("receiver_role", ROLE_LIBRARY))

            # Barcodes covered by a whole-package scan stay inside their
            # (transferred) package; barcodes scanned individually are taken
            # out of their opened live container.  The frozen waybill manifest
            # remains the shipment-time fact in either case.
            whole_scope_barcodes: set[str] = {
                str(bc) for target in package_targets for bc in target["scope_barcodes"]
            }
            volume_scanned = [bc for bc in received_barcodes if bc not in whole_scope_barcodes]

            for barcode in received_barcodes:
                volume = self._require_volume(barcode)
                volume["custodian"] = receiver
                volume["custodian_role"] = receiver_role
                volume["open_waybill_id"] = None
                if barcode in volume_scanned:
                    volume["location"] = {"package_id": None, "kind": None}
                volume.setdefault("custody_history", []).append(
                    {
                        "at": ts,
                        "party": receiver,
                        "role": receiver_role,
                        "via": "receipt",
                        "waybill_id": req.waybill_id,
                        "receipt_op_id": req.operation_id,
                        "note": "received by the receiving library",
                    }
                )
                volume["updated_at"] = ts
                self._save(self._volume_path(barcode), volume)

            # Remove individually scanned volumes from their live container's
            # current child list (the break gate guaranteed the container path
            # was opened).  Whole-package scopes keep their containment.
            for barcode in volume_scanned:
                direct_pid = barcode_direct_node.get(barcode)
                if not direct_pid:
                    continue
                container = self._require_package(str(direct_pid))
                if barcode in container.get("children", {}).get("volumes", []):
                    container["children"]["volumes"].remove(barcode)
                    container["updated_at"] = ts
                    self._save(self._package_path(str(direct_pid)), container)

            # Whole-package scans transfer the package nodes themselves too.
            transferred_package_ids: set[str] = set()
            for target in package_targets:
                root_node = nodes_by_id[str(target["package_id"])]
                for pid in self._subtree_package_ids(root_node, nodes_by_id):
                    transferred_package_ids.add(pid)
            for pid in transferred_package_ids:
                package = self._require_package(pid)
                package["custodian"] = receiver
                package["custodian_role"] = receiver_role
                package["updated_at"] = ts
                self._save(self._package_path(pid), package)

            receipt_entry = {
                "receipt_op_id": req.operation_id,
                "operation_id": req.operation_id,
                "at": ts,
                "operator": req.operator,
                "scans": [scan.to_dict() for scan in req.scans],
                "targets": package_targets,
                "received_barcodes": received_barcodes,
                "received_count": len(received_barcodes),
                "fingerprint": fp,
            }
            waybill.setdefault("receipts", []).append(receipt_entry)
            accepted = set(waybill.get("accepted_barcodes", [])) | set(received_barcodes)
            waybill["accepted_barcodes"] = sorted(accepted)
            manifest = list(waybill.get("barcodes", []))
            waybill["outstanding_barcodes"] = [b for b in manifest if b not in accepted]
            waybill["status"] = "completed" if not waybill["outstanding_barcodes"] else "partially_received"
            waybill["updated_at"] = ts
            self._save(self._waybill_path(req.waybill_id), waybill)

            result = {
                "ok": True,
                "receipt_op_id": req.operation_id,
                "operation_id": req.operation_id,
                "waybill_id": req.waybill_id,
                "operator": req.operator,
                "received_barcodes": received_barcodes,
                "received_count": len(received_barcodes),
                "whole_package_targets": package_targets,
                "waybill_status": waybill["status"],
                "accepted_barcodes": list(waybill["accepted_barcodes"]),
                "outstanding_barcodes": list(waybill["outstanding_barcodes"]),
                "received_at": ts,
                "idempotent_replay": False,
            }
            self._save(
                self._operation_path(req.operation_id),
                {
                    "schema": SCHEMA_OPERATION,
                    "operation_id": req.operation_id,
                    "kind": "receipt",
                    "waybill_id": req.waybill_id,
                    "fingerprint": fp,
                    "request": req.to_dict(),
                    "status": "committed",
                    "created_at": ts,
                    "committed_at": ts,
                    "result": result,
                },
            )
            return result

    @staticmethod
    def _first_unbroken_sealed_ancestor(
        node: Mapping[str, Any] | None,
        nodes_by_id: Mapping[str, Mapping[str, Any]],
        broken_seals: set[str],
    ) -> dict[str, Any] | None:
        """Return the nearest sealed ancestor (including ``node`` itself for
        the volume path) whose shipment seal has no break event."""
        current = node
        while current is not None:
            seal_no = current.get("seal_no")
            if seal_no and current.get("seal_state_at_ship") == "sealed" and str(seal_no) not in broken_seals:
                return {"package_id": current["package_id"], "seal_no": seal_no}
            parent_id = current.get("parent_package_id")
            current = nodes_by_id.get(str(parent_id)) if parent_id else None
        return None

    def _first_unbroken_sealed_path(
        self,
        direct_node: Mapping[str, Any] | None,
        nodes_by_id: Mapping[str, Mapping[str, Any]],
        broken_seals: set[str],
    ) -> dict[str, Any] | None:
        # For a volume scan the direct container is the first gate.
        return self._first_unbroken_sealed_ancestor(direct_node, nodes_by_id, broken_seals)

    @staticmethod
    def _subtree_package_ids(
        root_node: Mapping[str, Any], nodes_by_id: Mapping[str, Mapping[str, Any]]
    ) -> list[str]:
        ids: list[str] = []
        queue = [str(root_node["package_id"])]
        seen: set[str] = set()
        while queue:
            pid = queue.pop(0)
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)
            node = nodes_by_id.get(pid)
            if node is not None:
                queue.extend(str(child) for child in node.get("inner_package_ids", []))
        return ids

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def get_waybill(self, waybill_id: str) -> dict[str, Any]:
        return self._require_waybill(_check_id(waybill_id, "waybill_id"))

    def waybill_view(self, waybill_id: str) -> dict[str, Any]:
        waybill = self.get_waybill(waybill_id)
        accepted = set(waybill.get("accepted_barcodes", []))
        return {
            "waybill_id": waybill["waybill_id"],
            "operation_id": waybill.get("operation_id"),
            "status": waybill.get("status"),
            "sender": waybill.get("sender"),
            "carrier": waybill.get("carrier"),
            "receiver": waybill.get("receiver"),
            "shipped_at": waybill.get("shipped_at"),
            "top_level_package_ids": list(waybill.get("top_level_package_ids", [])),
            "package_count": len(waybill.get("packages", [])),
            "seals": [dict(seal) for seal in waybill.get("seals", [])],
            "manifest": [dict(row) for row in waybill.get("volumes", [])],
            "barcodes": list(waybill.get("barcodes", [])),
            "delivered_barcodes": list(waybill.get("accepted_barcodes", [])),
            "outstanding_barcodes": list(waybill.get("outstanding_barcodes", [])),
            "seal_events": [dict(event) for event in waybill.get("seal_events", [])],
            "receipts": [
                {
                    "receipt_op_id": r.get("receipt_op_id"),
                    "at": r.get("at"),
                    "operator": r.get("operator"),
                    "received_barcodes": list(r.get("received_barcodes", [])),
                    "received_count": r.get("received_count", len(r.get("received_barcodes", []))),
                    "targets": [dict(t) for t in r.get("targets", [])],
                    "scans": [dict(s) for s in r.get("scans", [])],
                }
                for r in waybill.get("receipts", [])
            ],
        }

    def list_waybills(self) -> list[dict[str, Any]]:
        result = []
        for name in list_json_names(self.disk, self.layout.handover_waybills):
            waybill = json_load(self.disk, self.layout.handover_waybills / name)
            result.append(
                {
                    "waybill_id": waybill["waybill_id"],
                    "status": waybill.get("status"),
                    "sender": waybill.get("sender"),
                    "carrier": waybill.get("carrier"),
                    "receiver": waybill.get("receiver"),
                    "shipped_at": waybill.get("shipped_at"),
                    "barcode_count": len(waybill.get("barcodes", [])),
                    "delivered_count": len(waybill.get("accepted_barcodes", [])),
                    "outstanding_count": len(waybill.get("outstanding_barcodes", [])),
                    "receipt_count": len(waybill.get("receipts", [])),
                }
            )
        result.sort(key=lambda item: (str(item.get("shipped_at", "")), item["waybill_id"]))
        return result

    def get_operation(self, operation_id: str) -> dict[str, Any]:
        record = self._load_operation(_check_id(operation_id, "operation_id"))
        if record is None:
            raise HandoverNotFoundError(f"handover operation {operation_id!r} does not exist")
        return record

    def list_operations(self, kind: str | None = None) -> list[dict[str, Any]]:
        result = []
        for name in list_json_names(self.disk, self.layout.handover_operations):
            record = json_load(self.disk, self.layout.handover_operations / name)
            if kind is not None and record.get("kind") != kind:
                continue
            result.append(
                {
                    "operation_id": record.get("operation_id"),
                    "kind": record.get("kind"),
                    "waybill_id": record.get("waybill_id"),
                    "status": record.get("status"),
                    "committed_at": record.get("committed_at"),
                    "recovered": bool(record.get("recovered")),
                }
            )
        result.sort(key=lambda item: str(item.get("committed_at") or ""))
        return result

    def overview(self) -> dict[str, Any]:
        return {
            "parties": len(self.list_parties()),
            "volumes": len(list_json_names(self.disk, self.layout.handover_volumes)),
            "packages": len(list_json_names(self.disk, self.layout.handover_packages)),
            "seals": len(list_json_names(self.disk, self.layout.handover_seals)),
            "waybills": len(list_json_names(self.disk, self.layout.handover_waybills)),
            "operations": len(list_json_names(self.disk, self.layout.handover_operations)),
            "suspended_volumes": len(self.list_volumes(suspended=True)),
            "open_waybills": [
                w["waybill_id"] for w in self.list_waybills() if w["status"] in ("in_transit", "partially_received")
            ],
        }

    # ------------------------------------------------------------------
    # Restart recovery
    # ------------------------------------------------------------------

    def recover(self) -> dict[str, Any]:
        """Reconcile handover tickets after a restart.

        * removes atomic-write temp leftovers (only inside handover dirs);
        * rebuilds missing operation-ledger records from committed waybill
          and receipt tickets so stable op-id retries replay the result;
        * reports referential issues without mutating business state.
        """
        with self._transaction():
            tmp_removed: list[str] = []
            for directory in (
                self.layout.handover_root,
                self.layout.handover_parties,
                self.layout.handover_volumes,
                self.layout.handover_packages,
                self.layout.handover_seals,
                self.layout.handover_waybills,
                self.layout.handover_operations,
                self.layout.handover_locks,
            ):
                if not self.disk.exists(directory):
                    continue
                for name in self.disk.list_names(directory):
                    if name.startswith(".") and ".tmp-" in name:
                        path = directory / name
                        self.disk.unlink(path, missing_ok=True)
                        tmp_removed.append(str(path))
                self.disk.fsync_dir(directory)

            operations_repaired: list[str] = []
            issues: list[str] = []

            for name in list_json_names(self.disk, self.layout.handover_waybills):
                waybill = json_load(self.disk, self.layout.handover_waybills / name)
                wid = str(waybill["waybill_id"])
                if self._load_operation(wid) is None:
                    result = self._ship_result_from_waybill(waybill, replay=False)
                    self._save(
                        self._operation_path(wid),
                        {
                            "schema": SCHEMA_OPERATION,
                            "operation_id": wid,
                            "kind": "shipment",
                            "waybill_id": wid,
                            "fingerprint": waybill.get("fingerprint"),
                            "request": {
                                "operation_id": wid,
                                "sender": waybill.get("sender"),
                                "carrier": waybill.get("carrier"),
                                "receiver": waybill.get("receiver"),
                                "packages": list(waybill.get("top_level_package_ids", [])),
                                "volume_acceptances": {
                                    row["barcode"]: row["acceptance_id"]
                                    for row in waybill.get("volumes", [])
                                },
                                "operator": waybill.get("operator"),
                            },
                            "status": "committed",
                            "created_at": waybill.get("shipped_at"),
                            "committed_at": now_iso(),
                            "result": result,
                            "recovered": True,
                        },
                    )
                    operations_repaired.append(f"shipment:{wid}")

                for receipt in waybill.get("receipts", []):
                    op_id = str(receipt["receipt_op_id"])
                    if self._load_operation(op_id) is not None:
                        continue
                    received = list(receipt.get("received_barcodes", []))
                    result = {
                        "ok": True,
                        "receipt_op_id": op_id,
                        "operation_id": op_id,
                        "waybill_id": wid,
                        "operator": receipt.get("operator"),
                        "received_barcodes": received,
                        "received_count": len(received),
                        "whole_package_targets": list(receipt.get("targets", [])),
                        "waybill_status": waybill.get("status"),
                        "accepted_barcodes": list(waybill.get("accepted_barcodes", [])),
                        "outstanding_barcodes": list(waybill.get("outstanding_barcodes", [])),
                        "received_at": receipt.get("at"),
                        "idempotent_replay": False,
                    }
                    self._save(
                        self._operation_path(op_id),
                        {
                            "schema": SCHEMA_OPERATION,
                            "operation_id": op_id,
                            "kind": "receipt",
                            "waybill_id": wid,
                            "fingerprint": receipt.get("fingerprint"),
                            "request": {
                                "operation_id": op_id,
                                "waybill_id": wid,
                                "scans": list(receipt.get("scans", [])),
                                "operator": receipt.get("operator"),
                            },
                            "status": "committed",
                            "created_at": receipt.get("at"),
                            "committed_at": now_iso(),
                            "result": result,
                            "recovered": True,
                        },
                    )
                    operations_repaired.append(f"receipt:{op_id}")

            # Lightweight referential audit.
            for name in list_json_names(self.disk, self.layout.handover_volumes):
                volume = json_load(self.disk, self.layout.handover_volumes / name)
                loc = volume.get("location", {})
                if loc.get("package_id") and self._load_package(str(loc["package_id"])) is None:
                    issues.append(f"volume {volume['barcode']} points at missing package {loc['package_id']}")
                wid = volume.get("open_waybill_id")
                if wid and self._load_waybill(str(wid)) is None:
                    issues.append(f"volume {volume['barcode']} points at missing waybill {wid}")

            return {
                "ok": not issues,
                "tmp_files_removed": tmp_removed,
                "operations_repaired": operations_repaired,
                "waybills": len(list_json_names(self.disk, self.layout.handover_waybills)),
                "volumes": len(list_json_names(self.disk, self.layout.handover_volumes)),
                "packages": len(list_json_names(self.disk, self.layout.handover_packages)),
                "issues": issues,
            }


def json_load(disk, path) -> dict[str, Any]:
    import json

    return json.loads(disk.read_bytes(path).decode("utf-8"))
