"""Adhesive material batches, usage treatments and recall quarantine.

This module adds the material-accounting and recall layer on top of the
capture station / QC / physical-handover services.  It simulates the studio's
fixing paste (修复浆糊) supply chain:
```

  raw batch registration (positive integer mg)
      -> mix several existing batches into one new batch (exactly conserved)
      -> record per-volume, per-treatment usage of one or more batches
      -> correct a treatment's whole usage detail (old version preserved)
      -> manager recalls any registered batch
```

Invariants enforced here
------------------------

* Weights are exact positive integers of milligrams.  A mix debits ``amount``
  from each named batch and produces a brand-new batch whose weight is
  exactly the sum of the debits.  Batch balances can never go negative, and
  debiting only part of a batch leaves the remainder intact.
* Every material consumed by a mix is considered to have been in contact with
  the whole batch and, recursively, with all of that batch's sources.  This
  contact closure is kept transitively no matter whether the source balance
  is later exhausted.
* One treatment (processing) per barcode per recording: a whole usage detail
  naming material batches and their consumed weights.  Its current version is
  the only fact for "actual material usage"; every superseded version stays
  readable.
* A correction is identified by the treatment id plus the expected current
  version.  It reverses exactly the current version's consumption (which is
  no longer counted) and applies the new consumption.  Some other version's
  consumption is never reversed, and no balance may go negative.
* Mix, treatment recording and correction are all-or-nothing: any accounting
  failure rejects the whole operation and persists nothing.
* A recall names one registered batch.  Querying it lists every barcode whose
  **current** usage hits that batch or any descendant batch mixed from it,
  with the treatment id, version and at least one path from the recalled
  batch to the batch actually used, plus current custodian, open waybill and
  that hit's disposition status.  Volumes that were historically shipped or
  received are included (custody comes from the current handover facts).
* Recalls are opened by the responsible manager (any registered party may
  act as the manager for this local simulation).  Recording/correcting usage
  after a recall is still accepted; the impact is judged against the
  corrected current facts, so stale impacts disappear and new ones appear.
* A custodian (library or studio) that physically holds a volume and has no
  pending receipt waybill may confirm one recall's disposition for that
  volume by naming the *complete* set of hit treatment versions checked.  A
  missing, stale or non-existent hit version rejects the whole confirmation
  and the decision document is kept.  A new recording/correction that
  produces an unconfirmed hit version puts the volume back to pending; other
  confirmed and still-hitting versions stay valid.  Each recall is checked
  independently; any recall with an unconfirmed hit blocks a new shipment.
* The original handover shipment entry point rejects, in the same transaction,
  any new waybill containing a volume that still has a pending recall hit, and
  reports the barcode and recall ids together.  Carrier delivery and receipt
  keep working under the original handover workflow; this layer never rewrites
  issued waybills, acceptance sheets or shipment receipts.
* Mixing, treatment recording/correction, recall opening, disposition
  confirmation, shipment and receipt may interleave between processes; the
  whole material ledger (which embeds the recall quarantine view) is one
  atomically-replaced JSON document guarded by one global flock, so every
  committed result corresponds to one complete serial order.
* Confirmed material facts survive restart; replaying a registration/mix/
  treatment/correction/recall/confirmation by its stable operation id returns
  the original receipt, and reusing that number for different content is
  rejected.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence

from .errors import (
    MaterialsConflictError,
    MaterialsError,
    MaterialsNotFoundError,
    MaterialsRejectionError,
    MaterialsStateError,
    MaterialsValidationError,
)
from .model import canonical_json, now_iso, validate_identifier
from .stores import read_json, write_json

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .station import CaptureStation

SCHEMA_LEDGER = "paper-repair-material-ledger/v1"

RECALL_OPEN = "open"
RECALL_CLOSED = "closed"

DISPOSITION_PENDING = "pending"
DISPOSITION_CONFIRMED = "confirmed"


def _check_id(value: Any, kind: str) -> str:
    if not isinstance(value, str):
        raise MaterialsValidationError(f"{kind} must be a string, got {value!r}")
    try:
        return validate_identifier(value, kind)
    except ValueError as exc:  # normalise the identifier error type
        raise MaterialsValidationError(str(exc)) from exc


def _check_weight(value: Any, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MaterialsValidationError(
            f"weight must be an integer number of milligrams, got {value!r}"
        )
    if value < 0 or (value == 0 and not allow_zero):
        raise MaterialsValidationError(
            f"weight must be a positive integer number of milligrams, got {value!r}"
        )
    return value


def _optional_text(value: Any, kind: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MaterialsValidationError(f"{kind} must be a string or null")
    return value.strip() or None


@dataclass(frozen=True)
class RecallDispositionConfirmation:
    """The complete set of hit treatment versions being confirmed."""

    recall_id: str
    barcode: str
    hits: tuple[tuple[str, int], ...] | None = None
    party: str | None = None
    operator: str = "local-entry"
    operation_id: str | None = None
    note: str | None = None

    @classmethod
    def coerce(
        cls, value: "RecallDispositionConfirmation | Mapping[str, Any]"
    ) -> "RecallDispositionConfirmation":
        if isinstance(value, RecallDispositionConfirmation):
            return value
        if not isinstance(value, Mapping):
            raise MaterialsValidationError("disposition confirmation must be a mapping")
        raw_hits = value.get("hits", value.get("confirmed_hits"))
        # ``None`` means "no hit list supplied at all"; an explicit empty list
        # means the caller claims there are no current hits (which the
        # service will reject unless the volume indeed has none).
        if raw_hits is not None and not isinstance(raw_hits, (list, tuple)):
            raise MaterialsValidationError(
                "hits must be a list of {treatment_id, version} entries"
            )
        hits: list[tuple[str, int]] = []
        for entry in raw_hits:
            if not isinstance(entry, Mapping):
                raise MaterialsValidationError("each hit must be a mapping")
            treatment_id = entry.get("treatment_id")
            if not isinstance(treatment_id, str):
                raise MaterialsValidationError("hit treatment_id must be a string")
            version = entry.get("version")
            if isinstance(version, bool) or not isinstance(version, int):
                raise MaterialsValidationError("hit version must be an integer")
            hits.append((treatment_id, version))
        return cls(
            recall_id=str(value.get("recall_id", "")),
            barcode=str(value.get("barcode", "")),
            hits=(tuple(hits) if raw_hits is not None else None),
            party=value.get("party"),
            operator=str(value.get("operator") or "local-entry"),
            operation_id=value.get("operation_id"),
            note=value.get("note"),
        )

    def fingerprint_dict(self) -> dict[str, Any]:
        return {
            "recall_id": self.recall_id,
            "barcode": self.barcode,
            "hits": (
                None
                if self.hits is None
                else sorted(
                    [{"treatment_id": tid, "version": ver} for tid, ver in self.hits],
                    key=lambda item: (item["treatment_id"], item["version"]),
                )
            ),
            "note": _optional_text(self.note, "note"),
        }


@dataclass
class Ledger:
    """In-memory image of the single durable material ledger document."""

    schema: str = SCHEMA_LEDGER
    batches: dict[str, dict[str, Any]] = field(default_factory=dict)
    treatments: dict[str, dict[str, Any]] = field(default_factory=dict)
    recalls: dict[str, dict[str, Any]] = field(default_factory=dict)
    operations: dict[str, dict[str, Any]] = field(default_factory=dict)
    sequence: int = 0
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "batches": self.batches,
            "treatments": self.treatments,
            "recalls": self.recalls,
            "operations": self.operations,
            "sequence": self.sequence,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "Ledger":
        if not data:
            return cls()
        return cls(
            schema=str(data.get("schema", SCHEMA_LEDGER)),
            batches=dict(data.get("batches", {})),
            treatments=dict(data.get("treatments", {})),
            recalls=dict(data.get("recalls", {})),
            operations=dict(data.get("operations", {})),
            sequence=int(data.get("sequence", 0)),
            updated_at=data.get("updated_at"),
        )


def _fingerprint(payload: Mapping[str, Any]) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(dict(payload))).hexdigest()


class MaterialsService:
    """Durable material accounting + recall workflow bound to a station."""

    def __init__(self, station: "CaptureStation") -> None:
        self.station = station
        self.disk = station.disk
        self.layout = station.layout

    # ------------------------------------------------------------------
    # Ledger IO / locking
    # ------------------------------------------------------------------

    @contextmanager
    def _transaction(self) -> Iterator[Ledger]:
        with self.disk.lock(self.layout.material_locks / "materials-global.lock"):
            ledger = self._load_ledger()
            yield ledger

    @contextmanager
    def _handover_transaction(self) -> Iterator[Ledger]:
        """Material + handover critical section, in that lock order.

        A disposition confirmation reads the volume's current custodian and
        open waybill before committing, so it must not interleave with a
        shipment or receipt.  Shipment elsewhere takes the same two locks in
        the same order, so every committed outcome of interleaved processes
        maps to one complete serial order.
        """
        with self.disk.lock(self.layout.material_locks / "materials-global.lock"):
            with self.disk.lock(self.layout.handover_locks / "handover-global.lock"):
                ledger = self._load_ledger()
                yield ledger

    def _load_ledger(self) -> Ledger:
        data = read_json(self.disk, self.layout.material_ledger)
        return Ledger.from_dict(data)

    def _commit(self, ledger: Ledger) -> None:
        ledger.sequence += 1
        ledger.updated_at = now_iso()
        write_json(self.disk, self.layout.material_ledger, ledger.to_dict())

    def _next_id(self, ledger: Ledger, prefix: str) -> str:
        ledger.sequence += 1
        return f"{prefix}-{ledger.sequence:06d}"

    def _replay(self, ledger: Ledger, operation_id: str | None, kind: str, fp: str) -> dict[str, Any] | None:
        if operation_id is None:
            return None
        record = ledger.operations.get(operation_id)
        if record is None:
            return None
        if record.get("kind") != kind:
            raise MaterialsConflictError(
                f"operation id {operation_id!r} was already used for a {record.get('kind')!r} operation"
            )
        if record.get("fingerprint") != fp:
            raise MaterialsConflictError(
                f"operation id {operation_id!r} was already used with a different request"
            )
        result = dict(record.get("result", {}))
        result["idempotent_replay"] = True
        return result

    def _remember(
        self,
        ledger: Ledger,
        operation_id: str | None,
        kind: str,
        fp: str,
        result: Mapping[str, Any],
    ) -> None:
        if operation_id is None:
            return
        ledger.operations[operation_id] = {
            "kind": kind,
            "fingerprint": fp,
            "result": {k: v for k, v in result.items() if k != "idempotent_replay"},
            "committed_at": now_iso(),
        }

    # ------------------------------------------------------------------
    # Registration / queries / mixing
    # ------------------------------------------------------------------

    def register_batch(
        self,
        batch_id: str,
        weight_mg: int,
        *,
        material: str | None = None,
        note: str | None = None,
        operation_id: str | None = None,
        registered_by: str | None = None,
        operator: str | None = None,
    ) -> dict[str, Any]:
        registered_by = registered_by or operator or "studio-storekeeper"
        batch_id = _check_id(batch_id, "batch_id")
        weight = _check_weight(weight_mg)
        material_text = _optional_text(material, "material")
        note_text = _optional_text(note, "note")
        fp = _fingerprint(
            {
                "kind": "register_batch",
                "batch_id": batch_id,
                "weight_mg": weight,
                "material": material_text,
                "note": note_text,
            }
        )
        with self._transaction() as ledger:
            replay = self._replay(ledger, operation_id, "register_batch", fp)
            if replay is not None:
                return replay
            if batch_id in ledger.batches:
                raise MaterialsConflictError(
                    f"batch {batch_id!r} is already registered; batch ids are unique"
                )
            ts = now_iso()
            record = {
                "batch_id": batch_id,
                "kind": "raw",
                "material": material_text,
                "balance_mg": weight,
                "initial_weight_mg": weight,
                "consumed_mg": 0,
                "inputs": [],
                "sources": [batch_id],
                "note": note_text,
                "registered_by": registered_by[:64],
                "registered_at": ts,
                "created_by_operation": operation_id,
            }
            ledger.batches[batch_id] = record
            result = {
                "ok": True,
                "kind": "batch_registered",
                "batch": self._batch_view(record),
                "idempotent_replay": False,
            }
            self._remember(ledger, operation_id, "register_batch", fp, result)
            self._commit(ledger)
            return result

    def batch_balance(self, batch_id: str) -> dict[str, Any]:
        ledger = self._load_ledger()
        record = ledger.batches.get(_check_id(batch_id, "batch_id"))
        if record is None:
            raise MaterialsNotFoundError(f"batch {batch_id!r} is not registered")
        return self._batch_view(record)

    def list_batches(self) -> list[dict[str, Any]]:
        ledger = self._load_ledger()
        return [self._batch_view(record) for record in sorted(ledger.batches.values(), key=lambda r: r["batch_id"])]

    @staticmethod
    def _batch_view(record: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "batch_id": record["batch_id"],
            "kind": record.get("kind"),
            "material": record.get("material"),
            "balance_mg": int(record.get("balance_mg", 0)),
            "initial_weight_mg": int(record.get("initial_weight_mg", 0)),
            "consumed_mg": int(record.get("consumed_mg", 0)),
            "inputs": [dict(item) for item in record.get("inputs", [])],
            "sources": list(record.get("sources", [])),
            "registered_at": record.get("registered_at"),
            "note": record.get("note"),
        }

    def mix_batches(
        self,
        inputs: Sequence[Mapping[str, Any]] | Mapping[str, int],
        *,
        output_batch_id: str | None = None,
        material: str | None = None,
        note: str | None = None,
        operator: str = "studio-mixer",
        operation_id: str | None = None,
        mixed_by: str | None = None,
    ) -> dict[str, Any]:
        """Debit several existing batches and produce one new batch.

        ``inputs`` is a sequence of ``{"batch_id", "amount_mg"}`` or a plain
        mapping ``{batch_id: amount_mg}``.  The new batch's weight is exactly
        the sum of the debits.  Any unknown batch, bad weight or insufficient
        balance rejects the whole mix and persists nothing.
        """
        if isinstance(inputs, Mapping):
            items = [{"batch_id": bid, "amount_mg": amount} for bid, amount in inputs.items()]
        elif isinstance(inputs, (list, tuple)):
            items = list(inputs)
        else:
            raise MaterialsValidationError(
                "mix inputs must be a mapping or a list of {batch_id, amount_mg}"
            )
        if not items:
            raise MaterialsValidationError("a mix needs at least one input batch")
        normalised: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, Mapping):
                raise MaterialsValidationError("each mix input must be a mapping")
            batch_id = _check_id(entry.get("batch_id"), "batch_id")
            amount = _check_weight(entry.get("amount_mg"))
            normalised.append({"batch_id": batch_id, "amount_mg": amount})
        deduped: dict[str, int] = {}
        for item in normalised:
            deduped[item["batch_id"]] = deduped.get(item["batch_id"], 0) + int(item["amount_mg"])
        inputs_norm = [
            {"batch_id": bid, "amount_mg": amount}
            for bid, amount in sorted(deduped.items())
        ]
        if output_batch_id is not None:
            output_batch_id = _check_id(output_batch_id, "output_batch_id")
        material_text = _optional_text(material, "material")
        note_text = _optional_text(note, "note")
        if mixed_by is not None:
            operator = mixed_by
        fp = _fingerprint(
            {
                "kind": "mix_batches",
                "inputs": inputs_norm,
                "output_batch_id": output_batch_id,
                "material": material_text,
                "note": note_text,
                "operator": operator,
            }
        )
        total = sum(item["amount_mg"] for item in inputs_norm)
        with self._transaction() as ledger:
            replay = self._replay(ledger, operation_id, "mix_batches", fp)
            if replay is not None:
                return replay

            reasons: list[dict[str, Any]] = []
            for item in inputs_norm:
                record = ledger.batches.get(item["batch_id"])
                if record is None:
                    reasons.append(
                        {
                            "code": "unknown_batch",
                            "message": f"batch {item['batch_id']!r} is not registered",
                            "batch_id": item["batch_id"],
                        }
                    )
                elif int(record.get("balance_mg", 0)) < item["amount_mg"]:
                    reasons.append(
                        {
                            "code": "insufficient_balance",
                            "message": f"batch {item['batch_id']!r} has "
                            f"{record.get('balance_mg')}mg but the mix asks for {item['amount_mg']}mg",
                            "batch_id": item["batch_id"],
                            "balance_mg": int(record.get("balance_mg", 0)),
                            "requested_mg": item["amount_mg"],
                        }
                    )
            resolved_output = output_batch_id or self._next_id(ledger, "BATCH")
            if resolved_output in ledger.batches:
                reasons.append(
                    {
                        "code": "duplicate_batch",
                        "message": f"output batch {resolved_output!r} already exists",
                        "batch_id": resolved_output,
                    }
                )
            if reasons:
                raise MaterialsRejectionError(
                    f"mix rejected with {len(reasons)} problem(s); no batch was debited",
                    reasons,
                )

            ts = now_iso()
            for item in inputs_norm:
                record = ledger.batches[item["batch_id"]]
                record["balance_mg"] = int(record["balance_mg"]) - item["amount_mg"]
                record["consumed_mg"] = int(record.get("consumed_mg", 0)) + item["amount_mg"]

            # Sources are the union of all input branches; the output's own id
            # is included so a recall on the output hits it directly.
            sources: set[str] = {resolved_output}
            for item in inputs_norm:
                sources.update(ledger.batches[item["batch_id"]].get("sources", []))
            output = {
                "batch_id": resolved_output,
                "kind": "mixed",
                "material": material_text or ledger.batches[inputs_norm[0]["batch_id"]].get("material"),
                "balance_mg": total,
                "initial_weight_mg": total,
                "consumed_mg": 0,
                "inputs": inputs_norm,
                "sources": sorted(sources),
                "note": note_text,
                "registered_by": operator[:64],
                "registered_at": ts,
                "created_by_operation": operation_id,
            }
            ledger.batches[resolved_output] = output
            result = {
                "ok": True,
                "kind": "mixed",
                "batch": self._batch_view(output),
                "total_mg": total,
                "inputs": inputs_norm,
                "idempotent_replay": False,
            }
            self._remember(ledger, operation_id, "mix_batches", fp, result)
            self._commit(ledger)
            return result

    # ------------------------------------------------------------------
    # Treatment (actual usage on a registered barcode)
    # ------------------------------------------------------------------

    def record_usage(
        self,
        barcode: str,
        usage: Sequence[Mapping[str, Any]] | Mapping[str, int],
        *,
        treatment_id: str | None = None,
        repair_id: str | None = None,
        operator: str = "restoration-operator",
        operation_id: str | None = None,
        note: str | None = None,
        recorded_by: str | None = None,
    ) -> dict[str, Any]:
        """Record one actual treatment's whole usage detail for a barcode."""
        barcode = _check_id(barcode, "barcode")
        usage_norm = self._normalise_usage(usage)
        operator = recorded_by or operator
        if treatment_id is not None:
            treatment_id = _check_id(treatment_id, "treatment_id")
        repair_id = _check_id(repair_id, "repair_id") if repair_id is not None else None
        note_text = _optional_text(note, "note")
        fp = _fingerprint(
            {
                "kind": "record_usage",
                "barcode": barcode,
                "usage": usage_norm,
                "treatment_id": treatment_id,
                "repair_id": repair_id,
                "operator": operator,
                "note": note_text,
            }
        )
        with self._transaction() as ledger:
            replay = self._replay(ledger, operation_id, "record_usage", fp)
            if replay is not None:
                return replay

            # The volume must be a registered handover barcode; the studio is
            # the natural entry point but any local entry may record usage.
            if self.station.handover._load_volume(barcode) is None:
                raise MaterialsNotFoundError(
                    f"barcode {barcode!r} is not registered in the handover service; "
                    "register the physical volume before recording material usage"
                )
            reasons = self._usage_reasons(ledger, usage_norm, {})
            resolved_treatment = treatment_id or self._next_id(ledger, "TRT")
            if resolved_treatment in ledger.treatments:
                reasons.append(
                    {
                        "code": "duplicate_treatment",
                        "message": f"treatment {resolved_treatment!r} already exists; "
                        "use the correction entry to change it",
                        "treatment_id": resolved_treatment,
                    }
                )
            if reasons:
                raise MaterialsRejectionError(
                    f"usage recording rejected with {len(reasons)} problem(s); nothing was debited",
                    reasons,
                )

            ts = now_iso()
            self._debit_usage(ledger, usage_norm)
            treatment = {
                "treatment_id": resolved_treatment,
                "barcode": barcode,
                "repair_id": repair_id,
                "current_version": 1,
                "versions": [],
                "registered_by": operator[:64],
                "created_at": ts,
                "updated_at": ts,
                "note": note_text,
            }
            version = self._make_usage_version(
                usage_norm,
                version=1,
                operator=operator,
                operation_id=operation_id,
                note=note_text,
                correction_of=None,
                previous_version=None,
                treatment_id=resolved_treatment,
                barcode=barcode,
            )
            treatment["versions"].append(version)
            ledger.treatments[resolved_treatment] = treatment
            result = {
                "ok": True,
                "kind": "usage_recorded",
                "treatment": self._treatment_view(treatment),
                "usage": version["usage"],
                "idempotent_replay": False,
            }
            self._remember(ledger, operation_id, "record_usage", fp, result)
            self._commit(ledger)
            return result

    def correct_usage(
        self,
        treatment_id: str,
        expected_version: int,
        usage: Sequence[Mapping[str, Any]] | Mapping[str, int],
        *,
        operator: str = "restoration-operator",
        operation_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Replace one treatment's current usage detail (whole-detail correction).

        The current version's debits are reversed, then the new detail is
        debited.  ``expected_version`` must match the treatment's current
        version; otherwise the whole correction is rejected.
        """
        treatment_id = _check_id(treatment_id, "treatment_id")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise MaterialsValidationError("expected_version must be an integer")
        usage_norm = self._normalise_usage(usage)
        note_text = _optional_text(note, "note")
        fp = _fingerprint(
            {
                "kind": "correct_usage",
                "treatment_id": treatment_id,
                "expected_version": expected_version,
                "usage": usage_norm,
                "operator": operator,
                "note": note_text,
            }
        )
        with self._transaction() as ledger:
            replay = self._replay(ledger, operation_id, "correct_usage", fp)
            if replay is not None:
                return replay

            treatment = ledger.treatments.get(treatment_id)
            if treatment is None:
                raise MaterialsNotFoundError(f"treatment {treatment_id!r} does not exist")
            current_version = int(treatment.get("current_version", 0))
            if expected_version != current_version:
                raise MaterialsConflictError(
                    f"treatment {treatment_id!r} is currently at version {current_version}; "
                    f"the correction expected version {expected_version} "
                    "(re-read the current version and retry)"
                )

            current = treatment["versions"][-1]
            # The correction replaces the current version, so the current
            # version's own debits are credited back before the new debits are
            # checked; the final balance must still be non-negative.
            credit = {
                str(item["batch_id"]): int(item["amount_mg"])
                for item in current.get("usage", [])
            }
            reasons = self._usage_reasons(ledger, usage_norm, credit)
            if reasons:
                raise MaterialsRejectionError(
                    f"correction rejected with {len(reasons)} problem(s); nothing was changed",
                    reasons,
                )

            ts = now_iso()
            # Reverse exactly the current version's consumption, then apply
            # this correction's consumption.
            self._credit_usage(ledger, current["usage"])
            self._debit_usage(ledger, usage_norm)
            new_version_no = current_version + 1
            version = self._make_usage_version(
                usage_norm,
                version=new_version_no,
                operator=operator,
                operation_id=operation_id,
                note=note_text,
                correction_of=treatment_id,
                previous_version=current_version,
                treatment_id=treatment_id,
                barcode=str(treatment["barcode"]),
            )
            version["reversed_usage"] = [dict(item) for item in current["usage"]]
            treatment["versions"].append(version)
            treatment["current_version"] = new_version_no
            treatment["updated_at"] = ts
            result = {
                "ok": True,
                "kind": "usage_corrected",
                "treatment": self._treatment_view(treatment),
                "usage": version["usage"],
                "reversed_usage": version["reversed_usage"],
                "idempotent_replay": False,
            }
            self._remember(ledger, operation_id, "correct_usage", fp, result)
            self._commit(ledger)
            return result

    @staticmethod
    def _normalise_usage(usage: Sequence[Mapping[str, Any]] | Mapping[str, int]) -> list[dict[str, Any]]:
        if isinstance(usage, Mapping):
            items = [{"batch_id": bid, "amount_mg": amount} for bid, amount in usage.items()]
        elif isinstance(usage, (list, tuple)):
            items = list(usage)
        else:
            raise MaterialsValidationError(
                "usage must be a mapping {batch_id: amount_mg} or a list of {batch_id, amount_mg}"
            )
        if not items:
            raise MaterialsValidationError("a usage detail needs at least one batch")
        merged: dict[str, int] = {}
        for entry in items:
            if not isinstance(entry, Mapping):
                raise MaterialsValidationError("each usage entry must be a mapping")
            batch_id = _check_id(entry.get("batch_id"), "batch_id")
            amount = _check_weight(entry.get("amount_mg"))
            merged[batch_id] = merged.get(batch_id, 0) + amount
        return [{"batch_id": bid, "amount_mg": amount} for bid, amount in sorted(merged.items())]

    def _usage_reasons(
        self,
        ledger: Ledger,
        usage: Sequence[Mapping[str, Any]],
        credit: Mapping[str, int],
    ) -> list[dict[str, Any]]:
        reasons: list[dict[str, Any]] = []
        for item in usage:
            record = ledger.batches.get(str(item["batch_id"]))
            if record is None:
                reasons.append(
                    {
                        "code": "unknown_batch",
                        "message": f"batch {item['batch_id']!r} is not registered",
                        "batch_id": item["batch_id"],
                    }
                )
                continue
            available = int(record.get("balance_mg", 0)) + int(credit.get(str(item["batch_id"]), 0))
            if available < int(item["amount_mg"]):
                reasons.append(
                    {
                        "code": "insufficient_balance",
                        "message": f"batch {item['batch_id']!r} has {available}mg available "
                        f"but the usage asks for {item['amount_mg']}mg",
                        "batch_id": item["batch_id"],
                        "available_mg": available,
                        "requested_mg": int(item["amount_mg"]),
                    }
                )
        return reasons

    @staticmethod
    def _debit_usage(ledger: Ledger, usage: Sequence[Mapping[str, Any]]) -> None:
        for item in usage:
            record = ledger.batches[str(item["batch_id"])]
            record["balance_mg"] = int(record["balance_mg"]) - int(item["amount_mg"])
            record["consumed_mg"] = int(record.get("consumed_mg", 0)) + int(item["amount_mg"])

    @staticmethod
    def _credit_usage(ledger: Ledger, usage: Sequence[Mapping[str, Any]]) -> None:
        for item in usage:
            record = ledger.batches[str(item["batch_id"])]
            record["balance_mg"] = int(record["balance_mg"]) + int(item["amount_mg"])
            record["consumed_mg"] = int(record.get("consumed_mg", 0)) - int(item["amount_mg"])

    def _make_usage_version(
        self,
        usage: Sequence[Mapping[str, Any]],
        *,
        version: int,
        operator: str,
        operation_id: str | None,
        note: str | None,
        correction_of: str | None,
        previous_version: int | None,
        treatment_id: str,
        barcode: str,
    ) -> dict[str, Any]:
        return {
            "version": version,
            "usage": [dict(item) for item in usage],
            "total_mg": sum(int(item["amount_mg"]) for item in usage),
            "recorded_by": operator[:64],
            "recorded_at": now_iso(),
            "operation_id": operation_id,
            "note": note,
            "correction_of": correction_of,
            "previous_version": previous_version,
            "treatment_id": treatment_id,
            "barcode": barcode,
        }

    def _treatment_view(self, treatment: Mapping[str, Any]) -> dict[str, Any]:
        current_version = int(treatment.get("current_version", 0))
        versions = [dict(version) for version in treatment.get("versions", [])]
        current = next((v for v in versions if int(v["version"]) == current_version), None)
        return {
            "treatment_id": treatment["treatment_id"],
            "barcode": treatment["barcode"],
            "repair_id": treatment.get("repair_id"),
            "current_version": current_version,
            "current_usage": [dict(item) for item in (current or {}).get("usage", [])],
            "total_mg": int((current or {}).get("total_mg", 0)),
            "created_at": treatment.get("created_at"),
            "updated_at": treatment.get("updated_at"),
            "versions": versions,
        }

    def batch_lineage(self, batch_id: str) -> dict[str, Any]:
        """Show a batch's upward inputs and downward used-by batches."""
        batch_id = _check_id(batch_id, "batch_id")
        ledger = self._load_ledger()
        record = ledger.batches.get(batch_id)
        if record is None:
            raise MaterialsNotFoundError(f"batch {batch_id!r} is not registered")
        used_by = [
            other["batch_id"]
            for other in ledger.batches.values()
            if any(str(item.get("batch_id")) == batch_id for item in other.get("inputs", []))
        ]
        used_by.sort()
        # A recall on the raw ancestor reaches every treatment that consumes
        # any batch whose source closure includes this batch, so lineage
        # reports those indirect hits as well as direct consumption.
        transitively_used = [
            {
                "treatment_id": treatment["treatment_id"],
                "barcode": treatment.get("barcode"),
                "version": int(treatment.get("current_version", 0)),
            }
            for treatment in ledger.treatments.values()
            if self._current_usage_hits_source(ledger, treatment, batch_id)
        ]
        transitively_used.sort(key=lambda row: (str(row["barcode"]), row["treatment_id"]))
        return {
            "batch": self._batch_view(record),
            "inputs": [dict(item) for item in record.get("inputs", [])],
            "sources": list(record.get("sources", [])),
            "used_by_batches": used_by,
            "used_by_treatments": [
                {
                    "treatment_id": treatment["treatment_id"],
                    "barcode": treatment.get("barcode"),
                    "version": int(treatment.get("current_version", 0)),
                }
                for treatment in ledger.treatments.values()
                if self._current_usage_uses(treatment, batch_id)
            ],
            "recall_reaches_treatments": transitively_used,
        }

    @staticmethod
    def _current_version_usage(treatment: Mapping[str, Any]) -> list[dict[str, Any]]:
        current = int(treatment.get("current_version", 0))
        for version in treatment.get("versions", []):
            if int(version.get("version", 0)) == current:
                return list(version.get("usage", []))
        return []

    def _current_usage_uses(self, treatment: Mapping[str, Any], batch_id: str) -> bool:
        return any(
            str(item.get("batch_id")) == batch_id
            for item in self._current_version_usage(treatment)
        )

    def _current_usage_hits_source(
        self, ledger: Ledger, treatment: Mapping[str, Any], batch_id: str
    ) -> bool:
        for item in self._current_version_usage(treatment):
            if batch_id in self._source_closure(ledger, str(item.get("batch_id"))):
                return True
        return False

    def get_treatment(self, treatment_id: str, *, include_history: bool = True) -> dict[str, Any]:
        ledger = self._load_ledger()
        treatment = ledger.treatments.get(_check_id(treatment_id, "treatment_id"))
        if treatment is None:
            raise MaterialsNotFoundError(f"treatment {treatment_id!r} does not exist")
        view = self._treatment_view(treatment)
        if not include_history:
            view.pop("versions", None)
        return view

    def list_treatments(self, *, barcode: str | None = None) -> list[dict[str, Any]]:
        ledger = self._load_ledger()
        if barcode is not None:
            barcode = _check_id(barcode, "barcode")
        result = [
            self._treatment_view(treatment)
            for treatment in ledger.treatments.values()
            if barcode is None or treatment.get("barcode") == barcode
        ]
        result.sort(key=lambda item: str(item.get("created_at")) + item["treatment_id"])
        return result

    # ------------------------------------------------------------------
    # Recall opening and impact queries
    # ------------------------------------------------------------------

    def open_recall(
        self,
        batch_id: str,
        *,
        recall_id: str | None = None,
        reason: str | None = None,
        opened_by: str = "studio-manager",
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        batch_id = _check_id(batch_id, "batch_id")
        if recall_id is not None:
            recall_id = _check_id(recall_id, "recall_id")
        reason_text = _optional_text(reason, "reason")
        fp = _fingerprint(
            {
                "kind": "open_recall",
                "batch_id": batch_id,
                "recall_id": recall_id,
                "reason": reason_text,
                "opened_by": opened_by,
            }
        )
        with self._transaction() as ledger:
            replay = self._replay(ledger, operation_id, "open_recall", fp)
            if replay is not None:
                return replay
            if batch_id not in ledger.batches:
                raise MaterialsNotFoundError(f"batch {batch_id!r} is not registered")
            resolved_recall = recall_id or self._next_id(ledger, "RCL")
            if resolved_recall in ledger.recalls:
                raise MaterialsConflictError(
                    f"recall {resolved_recall!r} already exists; recall ids are unique"
                )
            ts = now_iso()
            recall = {
                "recall_id": resolved_recall,
                "batch_id": batch_id,
                "status": RECALL_OPEN,
                "reason": reason_text,
                "opened_by": opened_by[:64],
                "opened_at": ts,
                "closed_at": None,
                "confirmations": {},
                "created_by_operation": operation_id,
            }
            ledger.recalls[resolved_recall] = recall
            result = {
                "ok": True,
                "kind": "recall_opened",
                "recall": self._recall_view(ledger, recall),
                "idempotent_replay": False,
            }
            self._remember(ledger, operation_id, "open_recall", fp, result)
            self._commit(ledger)
            return result

    def close_recall(self, recall_id: str, *, operator: str = "studio-manager") -> dict[str, Any]:
        recall_id = _check_id(recall_id, "recall_id")
        with self._transaction() as ledger:
            recall = ledger.recalls.get(recall_id)
            if recall is None:
                raise MaterialsNotFoundError(f"recall {recall_id!r} does not exist")
            if recall.get("status") == RECALL_CLOSED:
                return {
                    "ok": True,
                    "recall": self._recall_view(ledger, recall),
                    "idempotent_replay": True,
                }
            recall["status"] = RECALL_CLOSED
            recall["closed_at"] = now_iso()
            recall["closed_by"] = operator[:64]
            result = {
                "ok": True,
                "recall": self._recall_view(ledger, recall),
                "idempotent_replay": False,
            }
            self._commit(ledger)
            return result

    def _recall_view(self, ledger: Ledger, recall: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "recall_id": recall["recall_id"],
            "batch_id": recall["batch_id"],
            "status": recall.get("status", RECALL_OPEN),
            "reason": recall.get("reason"),
            "opened_by": recall.get("opened_by"),
            "opened_at": recall.get("opened_at"),
            "closed_at": recall.get("closed_at"),
            "closed_by": recall.get("closed_by"),
        }

    def get_recall(self, recall_id: str) -> dict[str, Any]:
        ledger = self._load_ledger()
        recall = ledger.recalls.get(_check_id(recall_id, "recall_id"))
        if recall is None:
            raise MaterialsNotFoundError(f"recall {recall_id!r} does not exist")
        return self._recall_view(ledger, recall)

    def list_recalls(self) -> list[dict[str, Any]]:
        ledger = self._load_ledger()
        result = [self._recall_view(ledger, recall) for recall in ledger.recalls.values()]
        result.sort(key=lambda item: str(item.get("opened_at")) + item["recall_id"])
        return result

    # -- path search ----------------------------------------------------

    def _find_path(self, ledger: Ledger, source_batch: str, target_batch: str) -> list[str] | None:
        """Shortest directed path source -> ... -> target over batch mixes."""
        if source_batch == target_batch:
            return [source_batch]
        # Build a child index: input batch -> output batches that consumed it.
        children: dict[str, list[str]] = {}
        for batch_id, record in ledger.batches.items():
            for item in record.get("inputs", []):
                parent = str(item.get("batch_id"))
                children.setdefault(parent, []).append(batch_id)
        queue: list[tuple[str, list[str]]] = [(source_batch, [source_batch])]
        seen = {source_batch}
        while queue:
            current, path = queue.pop(0)
            for child in sorted(children.get(current, [])):
                if child == target_batch:
                    return path + [child]
                if child not in seen:
                    seen.add(child)
                    queue.append((child, path + [child]))
        return None

    def _source_closure(self, ledger: Ledger, batch_id: str) -> set[str]:
        record = ledger.batches.get(batch_id)
        if record is None:
            return set()
        return set(record.get("sources", []) or [batch_id])

    def _impact_hits(self, ledger: Ledger, recall: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Every current treatment-version hit of one recall, with paths."""
        recall_batch = str(recall["batch_id"])
        hits: list[dict[str, Any]] = []
        for treatment in ledger.treatments.values():
            current_version = int(treatment.get("current_version", 0))
            current = next(
                (v for v in treatment.get("versions", []) if int(v["version"]) == current_version),
                None,
            )
            if current is None:
                continue
            matched: list[dict[str, Any]] = []
            for item in current.get("usage", []):
                batch_id = str(item.get("batch_id"))
                source_set = self._source_closure(ledger, batch_id)
                if recall_batch not in source_set:
                    continue
                path = self._find_path(ledger, recall_batch, batch_id)
                if path is None:
                    # Defensive: sources should always imply a real path.
                    path = [recall_batch, batch_id] if recall_batch != batch_id else [batch_id]
                matched.append(
                    {
                        "batch_id": batch_id,
                        "amount_mg": int(item.get("amount_mg", 0)),
                        "path": path,
                    }
                )
            if not matched:
                continue
            hits.append(
                {
                    "barcode": treatment.get("barcode"),
                    "treatment_id": treatment["treatment_id"],
                    "version": current_version,
                    "usage": [dict(item) for item in current.get("usage", [])],
                    "matched_batches": matched,
                    "paths": [entry["path"] for entry in matched],
                    "recorded_at": current.get("recorded_at"),
                }
            )
        hits.sort(key=lambda item: (str(item["barcode"]), item["treatment_id"]))
        return hits

    def _hit_key(self, treatment_id: str, version: int) -> str:
        return f"{treatment_id}@{int(version)}"

    def _volume_disposition(
        self,
        ledger: Ledger,
        recall: Mapping[str, Any],
        barcode: str,
        hits: Sequence[Mapping[str, Any]],
        *,
        include_waybill: bool = True,
    ) -> dict[str, Any]:
        confirmations = recall.get("confirmations", {}).get(barcode, {})
        current_pairs = sorted(
            (str(hit["treatment_id"]), int(hit["version"])) for hit in hits
        )
        # A confirmed pair remains valid only while it is still a current hit
        # of this recall; a new recording/correction produces a hit pair that
        # has never been confirmed and makes the volume pending again.
        confirmed_pairs = [
            pair
            for pair in current_pairs
            if self._hit_key(pair[0], pair[1]) in confirmations
        ]
        unconfirmed_pairs = [
            pair
            for pair in current_pairs
            if self._hit_key(pair[0], pair[1]) not in confirmations
        ]
        status = DISPOSITION_PENDING if unconfirmed_pairs else DISPOSITION_CONFIRMED
        result = {
            "barcode": barcode,
            "status": status,
            "hit_versions": sorted(int(hit["version"]) for hit in hits),
            "current_hits": [
                {"treatment_id": t, "version": v} for t, v in current_pairs
            ],
            "confirmed_hits": [
                {"treatment_id": t, "version": v} for t, v in confirmed_pairs
            ],
            "unconfirmed_hits": [
                {"treatment_id": t, "version": v} for t, v in unconfirmed_pairs
            ],
            "confirmed_versions": sorted(v for _, v in confirmed_pairs),
            "unconfirmed_versions": sorted(v for _, v in unconfirmed_pairs),
            "hits": [dict(hit) for hit in hits],
        }
        if include_waybill:
            result.update(self._volume_context(ledger, barcode))
        return result

    def _contact_for(self, party_id: str | None) -> dict[str, Any] | None:
        if not party_id:
            return None
        party = self.station.handover._load_party(str(party_id))
        if party is None:
            return {"party_id": party_id, "name": party_id, "role": None}
        return {
            "party_id": party.get("party_id"),
            "name": party.get("name"),
            "role": party.get("role"),
        }

    def _volume_context(self, ledger: Ledger, barcode: str) -> dict[str, Any]:
        volume = self.station.handover._load_volume(barcode)
        if volume is None:
            return {
                "custodian": None,
                "custodian_role": None,
                "contact": None,
                "open_waybill_id": None,
                "in_transit_waybill": None,
                "suspended": None,
            }
        open_wid = volume.get("open_waybill_id")
        waybill = self.station.handover._load_waybill(str(open_wid)) if open_wid else None
        return {
            "custodian": volume.get("custodian"),
            "custodian_role": volume.get("custodian_role"),
            # The contact person always follows the current physical holder;
            # a shipment or receipt that moves custody changes this field on
            # the next recall query without rewriting any waybill fact.
            "contact": self._contact_for(volume.get("custodian")),
            "open_waybill_id": open_wid,
            "in_transit_waybill": (
                {
                    "waybill_id": waybill["waybill_id"],
                    "status": waybill.get("status"),
                    "carrier": waybill.get("carrier"),
                    "receiver": waybill.get("receiver"),
                    "top_level_package_ids": list(waybill.get("top_level_package_ids", [])),
                }
                if waybill is not None
                else None
            ),
            "suspended": bool(volume.get("suspended")),
        }

    def recall_impact(self, recall_id: str) -> dict[str, Any]:
        """List current per-volume hits, custody, waybill and disposition."""
        ledger = self._load_ledger()
        recall = ledger.recalls.get(_check_id(recall_id, "recall_id"))
        if recall is None:
            raise MaterialsNotFoundError(f"recall {recall_id!r} does not exist")
        hits = self._impact_hits(ledger, recall)
        by_barcode: dict[str, list[dict[str, Any]]] = {}
        for hit in hits:
            by_barcode.setdefault(str(hit["barcode"]), []).append(hit)
        volumes: list[dict[str, Any]] = []
        for barcode in sorted(by_barcode):
            disposition = self._volume_disposition(ledger, recall, barcode, by_barcode[barcode])
            treatment_rows = []
            confirmed_pairs = {
                (pair["treatment_id"], pair["version"])
                for pair in disposition["confirmed_hits"]
            }
            for hit in by_barcode[barcode]:
                pair = (str(hit["treatment_id"]), int(hit["version"]))
                hit_status = (
                    DISPOSITION_CONFIRMED
                    if pair in confirmed_pairs
                    else DISPOSITION_PENDING
                )
                treatment_rows.append(
                    {
                        "treatment_id": hit["treatment_id"],
                        "version": hit["version"],
                        # per-hit disposition state (each current hit is
                        # either confirmed or still to be disposed)
                        "status": hit_status,
                        "confirmed": hit_status == DISPOSITION_CONFIRMED,
                        "paths": hit["paths"],
                        "matched_batches": hit["matched_batches"],
                        "amount_mg": sum(int(m["amount_mg"]) for m in hit["matched_batches"]),
                    }
                )
            disposition["treatments"] = treatment_rows
            volumes.append(disposition)
        pending = [v["barcode"] for v in volumes if v["status"] == DISPOSITION_PENDING]
        confirmed = [v["barcode"] for v in volumes if v["status"] == DISPOSITION_CONFIRMED]
        return {
            "recall": self._recall_view(ledger, recall),
            "affected_count": len(volumes),
            "pending_count": len(pending),
            "confirmed_count": len(confirmed),
            "pending_barcodes": pending,
            "confirmed_barcodes": confirmed,
            "volumes": volumes,
        }

    def recall_hits_for_barcode(self, barcode: str, recall_id: str) -> list[dict[str, Any]]:
        impact = self.recall_impact(recall_id)
        barcode = _check_id(barcode, "barcode")
        for volume in impact["volumes"]:
            if volume["barcode"] == barcode:
                return volume["hits"]
        return []

    # -- quarantine view used by the original handover ship gate ----------

    def _blockers_from_ledger(self, ledger: Ledger, barcode: str) -> list[dict[str, Any]]:
        """Pending hit reasons for one barcode across every open recall.

        Each blocker names the recall, the hit treatment/version and at least
        one material path, so the shipment gate can report both the barcode
        and the recall ids in one rejection batch.  This runs inside the
        caller's material critical section.
        """
        blockers: list[dict[str, Any]] = []
        for recall in ledger.recalls.values():
            if recall.get("status") != RECALL_OPEN:
                continue
            hits = [hit for hit in self._impact_hits(ledger, recall) if str(hit["barcode"]) == barcode]
            if not hits:
                continue
            disposition = self._volume_disposition(ledger, recall, barcode, hits)
            if disposition["status"] != DISPOSITION_PENDING:
                continue
            blockers.append(
                {
                    "recall_id": recall["recall_id"],
                    "batch_id": recall["batch_id"],
                    "hits": [
                        {
                            "treatment_id": hit["treatment_id"],
                            "version": hit["version"],
                            "unconfirmed": [
                                pair
                                for pair in disposition["unconfirmed_hits"]
                                if pair["treatment_id"] == hit["treatment_id"]
                                and pair["version"] == int(hit["version"])
                            ],
                            "paths": hit["paths"],
                        }
                        for hit in hits
                    ],
                }
            )
        return blockers

    def recall_blockers(self, barcode: str) -> list[dict[str, Any]]:
        """Pending hit reasons for one barcode across every open recall."""
        ledger = self._load_ledger()
        return self._blockers_from_ledger(ledger, _check_id(barcode, "barcode"))

    # ------------------------------------------------------------------
    # Disposition confirmation
    # ------------------------------------------------------------------

    def confirm_disposition(
        self,
        confirmation: RecallDispositionConfirmation | Mapping[str, Any],
    ) -> dict[str, Any]:
        conf = RecallDispositionConfirmation.coerce(confirmation)
        recall_id = _check_id(conf.recall_id, "recall_id")
        barcode = _check_id(conf.barcode, "barcode")
        if conf.hits is None:
            raise MaterialsValidationError(
                "a disposition confirmation must list every checked hit "
                "({treatment_id, version}); omitting the list is not enough"
            )
        for treatment_id, version in conf.hits:
            _check_id(treatment_id, "treatment_id")
            if isinstance(version, bool) or not isinstance(version, int):
                raise MaterialsValidationError("hit version must be an integer")
        hit_pairs = sorted(set(conf.hits))
        fp = _fingerprint(
            {
                "kind": "confirm_disposition",
                "recall_id": recall_id,
                "barcode": barcode,
                "hits": [{"treatment_id": t, "version": v} for t, v in hit_pairs],
                "note": _optional_text(conf.note, "note"),
            }
        )
        with self._handover_transaction() as ledger:
            replay = self._replay(ledger, conf.operation_id, "confirm_disposition", fp)
            if replay is not None:
                return replay

            recall = ledger.recalls.get(recall_id)
            if recall is None:
                raise MaterialsNotFoundError(f"recall {recall_id!r} does not exist")
            if recall.get("status") != RECALL_OPEN:
                raise MaterialsStateError(f"recall {recall_id!r} is not open")
            volume = self.station.handover._load_volume(barcode)
            if volume is None:
                raise MaterialsNotFoundError(f"barcode {barcode!r} is not registered")
            if volume.get("open_waybill_id"):
                raise MaterialsStateError(
                    f"volume {barcode!r} is still on open waybill "
                    f"{volume['open_waybill_id']!r}; disposition is confirmed only by the "
                    "party physically holding it once no receipt is pending"
                )
            holder = conf.party or volume.get("custodian")
            if holder != volume.get("custodian"):
                raise MaterialsStateError(
                    f"only the current custodian {volume.get('custodian')!r} may confirm "
                    f"disposition for {barcode!r}; given party {holder!r}"
                )
            holder_role = str(volume.get("custodian_role") or "other")
            if holder_role not in ("studio", "library"):
                raise MaterialsStateError(
                    f"volume {barcode!r} is currently held by {holder!r} as {holder_role!r}; "
                    "disposition is confirmed by the studio or receiving library that "
                    "physically holds it"
                )

            hits = [hit for hit in self._impact_hits(ledger, recall) if str(hit["barcode"]) == barcode]
            if not hits:
                raise MaterialsRejectionError(
                    f"volume {barcode!r} currently has no hit for recall {recall_id!r}; "
                    "there is nothing to confirm",
                    [
                        {
                            "code": "no_current_hit",
                            "message": f"barcode {barcode!r} is not affected by recall {recall_id!r}",
                            "recall_id": recall_id,
                            "barcode": barcode,
                        }
                    ],
                )
            current_pairs = {
                (str(hit["treatment_id"]), int(hit["version"])) for hit in hits
            }
            given = set(hit_pairs)
            missing = sorted(current_pairs - given)
            stale = sorted(given - current_pairs)
            if missing or stale:
                reasons = []
                for treatment_id, version in missing:
                    reasons.append(
                        {
                            "code": "missing_hit",
                            "message": f"hit {treatment_id}@v{version} is current but was not "
                            "listed for confirmation",
                            "treatment_id": treatment_id,
                            "version": version,
                        }
                    )
                for treatment_id, version in stale:
                    reasons.append(
                        {
                            "code": "stale_hit",
                            "message": f"hit {treatment_id}@v{version} is not a current hit for "
                            "this recall (superseded or corrected)",
                            "treatment_id": treatment_id,
                            "version": version,
                        }
                    )
                raise MaterialsRejectionError(
                    f"disposition confirmation for {barcode!r} rejected: the hit list is "
                    "incomplete or out of date; no decision was recorded",
                    reasons,
                )

            ts = now_iso()
            confirmations = recall.setdefault("confirmations", {}).setdefault(barcode, {})
            decision = {
                "recall_id": recall_id,
                "barcode": barcode,
                "party": holder,
                "operator": conf.operator,
                "confirmed_hits": [
                    {"treatment_id": t, "version": v} for t, v in sorted(current_pairs)
                ],
                "status": DISPOSITION_CONFIRMED,
                "at": ts,
                "note": _optional_text(conf.note, "note"),
                "operation_id": conf.operation_id,
            }
            for treatment_id, version in current_pairs:
                key = self._hit_key(treatment_id, version)
                existing = confirmations.get(key)
                if existing is None:
                    confirmations[key] = {
                        "treatment_id": treatment_id,
                        "version": version,
                        "status": DISPOSITION_CONFIRMED,
                        "confirmed_at": ts,
                        "party": holder,
                        "operator": conf.operator,
                        "note": _optional_text(conf.note, "note"),
                        "decision": decision,
                        "histories": [decision],
                    }
                else:
                    existing["status"] = DISPOSITION_CONFIRMED
                    existing["confirmed_at"] = ts
                    existing["party"] = holder
                    existing.setdefault("histories", []).append(decision)
            result = {
                "ok": True,
                "kind": "disposition_confirmed",
                "recall_id": recall_id,
                "barcode": barcode,
                "confirmed_hits": [
                    {"treatment_id": t, "version": v} for t, v in sorted(current_pairs)
                ],
                "status": DISPOSITION_CONFIRMED,
                "decision": decision,
                "idempotent_replay": False,
            }
            self._remember(ledger, conf.operation_id, "confirm_disposition", fp, result)
            self._commit(ledger)
            return result

    # ------------------------------------------------------------------
    # Query / diagnostics / recovery
    # ------------------------------------------------------------------

    def volume_material_view(self, barcode: str) -> dict[str, Any]:
        barcode = _check_id(barcode, "barcode")
        ledger = self._load_ledger()
        treatments = [
            self._treatment_view(treatment)
            for treatment in ledger.treatments.values()
            if treatment.get("barcode") == barcode
        ]
        treatments.sort(key=lambda item: str(item.get("created_at")) + item["treatment_id"])
        recall_rows = []
        for recall in ledger.recalls.values():
            if recall.get("status") != RECALL_OPEN:
                continue
            hits = [hit for hit in self._impact_hits(ledger, recall) if str(hit["barcode"]) == barcode]
            if not hits:
                continue
            disposition = self._volume_disposition(ledger, recall, barcode, hits)
            recall_rows.append(
                {
                    "recall_id": recall["recall_id"],
                    "batch_id": recall["batch_id"],
                    "status": disposition["status"],
                    "hit_versions": disposition["hit_versions"],
                    "confirmed_versions": disposition["confirmed_versions"],
                    "unconfirmed_versions": disposition["unconfirmed_versions"],
                }
            )
        context = self._volume_context(ledger, barcode)
        if not treatments and self.station.handover._load_volume(barcode) is None:
            raise MaterialsNotFoundError(f"barcode {barcode!r} is not registered")
        return {
            "barcode": barcode,
            **context,
            "treatments": treatments,
            "open_recalls": recall_rows,
            "has_pending_recall": any(row["status"] == DISPOSITION_PENDING for row in recall_rows),
            "pending_recall_ids": [
                row["recall_id"] for row in recall_rows
                if row["status"] == DISPOSITION_PENDING
            ],
        }

    def overview(self) -> dict[str, Any]:
        ledger = self._load_ledger()
        recalls = [self._recall_view(ledger, recall) for recall in ledger.recalls.values()]
        open_recalls = [r["recall_id"] for r in recalls if r.get("status") == RECALL_OPEN]
        pending = 0
        for recall in ledger.recalls.values():
            if recall.get("status") != RECALL_OPEN:
                continue
            hits = self._impact_hits(ledger, recall)
            by_barcode: dict[str, list[dict[str, Any]]] = {}
            for hit in hits:
                by_barcode.setdefault(str(hit["barcode"]), []).append(hit)
            for barcode, volume_hits in by_barcode.items():
                if self._volume_disposition(
                    ledger, recall, barcode, volume_hits, include_waybill=False
                )["status"] == DISPOSITION_PENDING:
                    pending += 1
        return {
            "batches": len(ledger.batches),
            "treatments": len(ledger.treatments),
            "recalls": len(recalls),
            "open_recalls": sorted(open_recalls),
            "pending_dispositions": pending,
            "sequence": int(ledger.sequence),
        }

    def recover(self) -> dict[str, Any]:
        """Validate the ledger after restart and remove atomic-write leftovers."""
        with self.disk.lock(self.layout.material_locks / "materials-global.lock"):
            tmp_removed: list[str] = []
            for directory in (self.layout.materials_root, self.layout.material_locks):
                if not self.disk.exists(directory):
                    continue
                for name in self.disk.list_names(directory):
                    if name.startswith(".") and ".tmp-" in name:
                        self.disk.unlink(directory / name, missing_ok=True)
                        tmp_removed.append(str(directory / name))
                self.disk.fsync_dir(directory)
            ledger = self._load_ledger()
            issues: list[str] = []
            for batch_id, record in ledger.batches.items():
                if int(record.get("balance_mg", 0)) < 0:
                    issues.append(f"batch {batch_id} has a negative balance")
                for item in record.get("inputs", []):
                    if str(item.get("batch_id")) not in ledger.batches:
                        issues.append(
                            f"batch {batch_id} references missing input {item.get('batch_id')!r}"
                        )
            for treatment_id, treatment in ledger.treatments.items():
                versions = treatment.get("versions", [])
                if not versions:
                    issues.append(f"treatment {treatment_id} has no usage versions")
                current = int(treatment.get("current_version", 0))
                if current and current not in {int(v.get("version", 0)) for v in versions}:
                    issues.append(f"treatment {treatment_id} current version {current} is missing")
            for recall in ledger.recalls.values():
                if recall.get("batch_id") not in ledger.batches:
                    issues.append(
                        f"recall {recall.get('recall_id')} references missing batch "
                        f"{recall.get('batch_id')!r}"
                    )
            return {
                "ok": not issues,
                "tmp_files_removed": tmp_removed,
                "batches": len(ledger.batches),
                "treatments": len(ledger.treatments),
                "recalls": len(ledger.recalls),
                "operations": len(ledger.operations),
                "issues": issues,
            }


__all__ = [
    "MaterialsService",
    "RecallDispositionConfirmation",
    "SCHEMA_LEDGER",
    "RECALL_OPEN",
    "RECALL_CLOSED",
    "DISPOSITION_PENDING",
    "DISPOSITION_CONFIRMED",
]
