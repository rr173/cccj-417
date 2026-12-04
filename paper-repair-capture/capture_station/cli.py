"""Command-line interface for the capture station and fault simulator."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from .errors import HandoverError, MaterialsError, QcError
from .fault_sim import run_all as run_fault_matrix
from .faults import FaultController
from .handover import ReceiptRequest, ShipmentRequest
from .materials import RecallDispositionConfirmation
from .model import PhotoInput, ReadCredential, SubmitRequest, json_dumps
from .station import CaptureStation
from .testing import deterministic_photo, test_bytes


def _add_storage_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--archive-dir", required=True, help="photo archive directory")
    parser.add_argument("--ticket-dir", required=True, help="separate station ticket directory")


def parse_page_specs(spec: str, default_per_page: int = 2) -> list[tuple[str, int]]:
    pages: list[tuple[str, int]] = []
    for raw in spec.split(","):
        item = raw.strip()
        if not item:
            continue
        name, separator, count_text = item.partition(":")
        name = name.strip()
        count = int(count_text) if separator and count_text.strip() else default_per_page
        if count < 1 or count > 10_000:
            raise argparse.ArgumentTypeError("page photo count must be between 1 and 10000")
        pages.append((name, count))
    if not pages:
        raise argparse.ArgumentTypeError("at least one page is required")
    return pages


def build_request(args: argparse.Namespace) -> SubmitRequest:
    page_specs = parse_page_specs(args.pages, args.per_page)
    photos = []
    for page, count in page_specs:
        for sequence in range(1, count + 1):
            seed = f"{args.seed or 'cli'}:{args.repair}:{args.operation}:{page}:{sequence}"
            photos.append(
                deterministic_photo(
                    page,
                    sequence,
                    seed=seed,
                    size=args.size,
                )
            )
    return SubmitRequest(
        operation_id=args.operation,
        repair_id=args.repair,
        photos=tuple(photos),
        client=args.client,
        metadata={"source": "cli", "page_specs": args.pages},
    )


def load_photo_manifest(path: str) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        entries = data.get("photos")
        if not isinstance(entries, list):
            raise SystemExit("photo manifest must contain a 'photos' list")
    elif isinstance(data, list):
        entries = data
    else:
        raise SystemExit("photo manifest must be a JSON list or {'photos': [...]}")
    return entries


def build_request_from_manifest(args: argparse.Namespace) -> SubmitRequest:
    """Build a submission from an explicit per-photo test-byte manifest.

    Each entry is ``{"page", "sequence", "seed"}`` (optional ``size``); the
    bytes are ``test_bytes(seed, size)`` so re-shoots can share byte content
    across different coordinates/versions deterministically.
    """
    entries = load_photo_manifest(args.photos_json)
    photos: list[PhotoInput] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise SystemExit(f"photo manifest entry {index} must be an object")
        page = entry["page"]
        sequence = int(entry["sequence"])
        seed = str(
            entry.get("seed")
            or f"{args.seed or 'manifest'}:{args.repair}:{args.operation}:{page}:{sequence}"
        )
        size = int(entry.get("size", args.size))
        photos.append(
            PhotoInput(page=page, sequence=sequence, data=test_bytes(seed, size))
        )
    return SubmitRequest(
        operation_id=args.operation,
        repair_id=args.repair,
        photos=tuple(photos),
        client=args.client,
        metadata={"source": "cli-photo-manifest", "manifest": args.photos_json},
    )


def cmd_submit(args: argparse.Namespace) -> int:
    fault = None
    if args.fault_point:
        fault = FaultController(triggers={args.fault_point: "process_exit"})
    station = CaptureStation(args.archive_dir, args.ticket_dir, fault=fault)
    request = (
        build_request_from_manifest(args)
        if getattr(args, "photos_json", None)
        else build_request(args)
    )
    result = station.submit_repair(request)
    print(json_dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0


def cmd_recover(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    report = station.recover()
    payload = report.to_dict()
    # Reconcile the dual-review QC workflow as part of the same restart
    # entry point.  QC facts are atomic JSON tickets plus private evidence
    # copies; this sweeps interrupted leftovers and regenerates audit tickets.
    payload["qc_recovery"] = station.recover_qc()
    payload["handover_recovery"] = station.recover_handover()
    payload["materials_recovery"] = station.recover_materials()
    print(json_dumps(payload, indent=2, sort_keys=True))
    return 0


def cmd_lease(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    if args.version is None:
        reader = station.open_current_reader(args.repair, holder=args.holder)
    else:
        reader = station.open_version_reader(
            args.repair, args.version, holder=args.holder
        )
    payload = reader.credential.to_dict()
    payload["repair_pages"] = list(reader.pages())
    payload["photo_count"] = len(reader.list_photos())
    print(json_dumps(payload, indent=2, sort_keys=True))
    if args.credential_out:
        Path(args.credential_out).write_text(reader.credential.to_json(), encoding="utf-8")
    return 0


def _credential_from_args(args: argparse.Namespace) -> ReadCredential:
    if args.credential_file:
        return ReadCredential.from_json(Path(args.credential_file).read_text(encoding="utf-8"))
    if args.credential_json:
        return ReadCredential.from_json(args.credential_json)
    raise SystemExit("one of --credential-json or --credential-file is required")


def cmd_read(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    reader = station.resume_reader(_credential_from_args(args))
    if args.page is None or args.sequence is None:
        print(
            json_dumps(
                {
                    "repair_id": reader.repair_id,
                    "version": reader.version,
                    "pages": reader.pages(),
                    "photos": [info.to_dict() for info in reader.list_photos()],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    data = reader.read_photo(args.page, args.sequence)
    if args.output:
        Path(args.output).write_bytes(data)
        print(json_dumps({"written": args.output, "size": len(data)}, sort_keys=True))
    else:
        import hashlib

        print(
            json_dumps(
                {
                    "page": args.page,
                    "sequence": args.sequence,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "prefix_hex": data[:16].hex(),
                },
                sort_keys=True,
            )
        )
    return 0


def cmd_withdraw(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    record = station.withdraw_version(
        args.repair, args.version, reason=args.reason, operator=args.operator
    )
    print(json_dumps(record, indent=2, sort_keys=True))
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    reader = station.resume_reader(_credential_from_args(args))
    record = reader.release()
    print(json_dumps(record, indent=2, sort_keys=True))
    return 0


def cmd_gc(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    result = station.garbage_collect(dry_run=args.dry_run)
    print(json_dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0


def cmd_fault_matrix(args: argparse.Namespace) -> int:
    report = run_fault_matrix()
    text = json_dumps(report, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    print(
        f"fault matrix: {report['matrix_passed']}/{report['matrix_count']} points passed; "
        f"acknowledged reboot={report['acknowledged_reboot']['ok']}; "
        f"lease/gc scenario={report['lease_reboot_gc']['ok']}; overall={report['ok']}"
    )
    if args.full_json:
        print(text)
    return 0 if report["ok"] else 1


# ---------------------------------------------------------------------------
# Dual-review QC workflow
# ---------------------------------------------------------------------------

def _read_json_arg(file_path: str | None, inline: str | None) -> Any:
    if inline is not None:
        return json.loads(inline)
    if file_path:
        return json.loads(Path(file_path).read_text(encoding="utf-8"))
    raise SystemExit("one of --items-file/--items-json (or the equivalent mapping file) is required")


def _extract_list(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    raise SystemExit(f"expected a JSON list or an object with one of {keys}")


def _qc_error_payload(exc: QcError) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": {"type": type(exc).__name__, "message": str(exc)}}
    conflicts = getattr(exc, "conflicts", None)
    if conflicts:
        payload["error"]["conflicts"] = conflicts
    return payload


def cmd_qc(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    qc = station.qc
    try:
        command = args.qc_command

        if command == "create":
            assignments = None
            if args.assignments_file:
                payload = _read_json_arg(args.assignments_file, None)
                assignments = _extract_list(payload, "assignments", "mapping", "slots")
            view = qc.create_order(
                args.repair,
                args.version,
                args.reviewer,
                assignments,
                order_id=args.order_id,
                created_by=args.created_by,
            )
            print(json_dumps({"ok": True, "view": view}, indent=2, sort_keys=True))
            return 0

        if command == "list":
            orders = qc.list_orders(args.repair)
            summary = [
                {
                    "order_id": o["order_id"],
                    "repair_id": o["repair_id"],
                    "status": o["status"],
                    "reviewers": o["reviewers"],
                    "current_round": o["current_round"],
                    "slot_count": len(o["slot_numbers"]),
                    "acceptance_id": o.get("acceptance_id"),
                    "created_at": o.get("created_at"),
                }
                for o in orders
            ]
            print(json_dumps({"ok": True, "orders": summary}, indent=2, sort_keys=True))
            return 0

        if command == "show":
            view = qc.order_view(args.order)
            print(json_dumps(view, indent=2, sort_keys=True))
            return 0

        if command == "submit":
            payload = _read_json_arg(args.items_file, args.items_json)
            if isinstance(payload, dict) and "items" in payload and not isinstance(payload, list):
                items = payload["items"]
                reviewer = args.reviewer or payload.get("reviewer")
                round_no = args.round if args.round is not None else payload.get("round")
                batch_id = args.batch_id or payload.get("batch_id")
            else:
                items = payload
                reviewer = args.reviewer
                round_no = args.round
                batch_id = args.batch_id
            if not reviewer:
                raise SystemExit("qc submit requires --reviewer (or reviewer in the batch file)")
            if round_no is None:
                raise SystemExit("qc submit requires --round (or round in the batch file)")
            result = qc.submit_batch(
                args.order, reviewer, int(round_no), items, batch_id=batch_id
            )
            print(json_dumps(result, indent=2, sort_keys=True))
            return 0

        if command == "advance":
            payload = _read_json_arg(args.mapping_file, args.mapping_json)
            mapping = _extract_list(payload, "mapping", "assignments", "slots")
            view = qc.advance_round(
                args.order, args.version, mapping, operator=args.operator
            )
            print(json_dumps({"ok": True, "view": view}, indent=2, sort_keys=True))
            return 0

        if command == "release":
            result = qc.release_order(args.order, operator=args.operator)
            print(json_dumps(result, indent=2, sort_keys=True))
            return 0

        if command == "acceptance":
            acceptance = qc.get_acceptance(args.acceptance_id)
            print(json_dumps(acceptance, indent=2, sort_keys=True))
            return 0

        if command == "evidence":
            data, entry = qc.read_acceptance_bytes(
                args.acceptance_id,
                evidence_id=args.evidence_id,
                judgment_id=args.judgment,
                round_no=args.round,
                slot_no=args.slot,
            )
            if args.output:
                Path(args.output).write_bytes(data)
                print(
                    json_dumps(
                        {"written": args.output, "size": len(data),
                         "sha256": hashlib.sha256(data).hexdigest(),
                         "evidence": entry},
                        indent=2, sort_keys=True,
                    )
                )
            else:
                print(
                    json_dumps(
                        {
                            "evidence": entry,
                            "size": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "prefix_hex": data[:16].hex(),
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
            return 0

        if command == "verify-acceptance":
            report = qc.verify_acceptance_evidence(args.acceptance_id)
            print(json_dumps(report, indent=2, sort_keys=True))
            return 0 if report.get("ok") else 1

        if command == "order-evidence":
            data, entry = qc.read_order_evidence(args.order, args.round, args.slot)
            if args.output:
                Path(args.output).write_bytes(data)
                print(
                    json_dumps(
                        {"written": args.output, "size": len(data),
                         "sha256": hashlib.sha256(data).hexdigest(),
                         "evidence": entry},
                        indent=2, sort_keys=True,
                    )
                )
            else:
                print(
                    json_dumps(
                        {
                            "order_id": args.order,
                            "evidence": entry,
                            "size": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "prefix_hex": data[:16].hex(),
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
            return 0

        if command == "recover":
            report = qc.recover()
            print(json_dumps(report, indent=2, sort_keys=True))
            return 0 if report.get("ok") else 1

        raise SystemExit(f"unknown qc command {command!r}")
    except QcError as exc:
        print(json_dumps(_qc_error_payload(exc), indent=2, sort_keys=True), file=sys.stderr)
        return 2


# ---------------------------------------------------------------------------
# Physical paper handover (studio / carrier / receiving library local entry)
# ---------------------------------------------------------------------------

def _handover_error_payload(exc: HandoverError) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": {"type": type(exc).__name__, "message": str(exc)}}
    reasons = getattr(exc, "reasons", None)
    if reasons:
        payload["error"]["reasons"] = reasons
    return payload


def cmd_handover(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    h = station.handover
    try:
        command = args.handover_command

        if command == "party-register":
            out = h.register_party(args.party, args.role, args.name)
            print(json_dumps({"ok": True, **out}, indent=2, sort_keys=True))
            return 0

        if command == "parties":
            print(json_dumps({"ok": True, "parties": h.list_parties()}, indent=2, sort_keys=True))
            return 0

        if command == "volume-register":
            out = h.register_volume(
                args.barcode, args.repair, args.custodian,
                suspended=bool(args.suspended), reason=args.reason,
            )
            print(json_dumps({"ok": True, "volume": out}, indent=2, sort_keys=True))
            return 0

        if command == "volume-show":
            print(json_dumps({"ok": True, "volume": h.volume_status(args.barcode)},
                             indent=2, sort_keys=True))
            return 0

        if command == "volumes":
            suspended = None
            if args.suspended:
                suspended = True
            elif args.unsuspended:
                suspended = False
            volumes = h.list_volumes(
                repair_id=args.repair, custodian=args.custodian, suspended=suspended
            )
            print(json_dumps({"ok": True, "volumes": volumes, "count": len(volumes)},
                             indent=2, sort_keys=True))
            return 0

        if command == "suspend":
            out = h.suspend_volume(args.barcode, actor=args.actor, reason=args.reason)
            print(json_dumps({"ok": True, **out}, indent=2, sort_keys=True))
            return 0

        if command == "resume":
            out = h.resume_volume(args.barcode, actor=args.actor, reason=args.reason)
            print(json_dumps({"ok": True, **out}, indent=2, sort_keys=True))
            return 0

        if command == "package-create":
            out = h.create_package(args.package, args.kind, custodian=args.custodian)
            print(json_dumps({"ok": True, "package": out}, indent=2, sort_keys=True))
            return 0

        if command == "package-show":
            print(json_dumps({"ok": True, "tree": h.package_tree(args.package)},
                             indent=2, sort_keys=True))
            return 0

        if command == "packages":
            sealed_filter = True if args.sealed else False if args.unsealed else None
            packages = h.list_packages(kind=args.kind, custodian=args.custodian,
                                       sealed=sealed_filter)
            print(json_dumps({"ok": True, "packages": packages, "count": len(packages)},
                             indent=2, sort_keys=True))
            return 0

        if command == "package-add-volume":
            tree = h.add_volume_to_package(args.package, args.barcode, custodian=args.custodian)
            print(json_dumps({"ok": True, "tree": tree}, indent=2, sort_keys=True))
            return 0

        if command == "package-remove-volume":
            tree = h.remove_volume_from_package(args.package, args.barcode, custodian=args.custodian)
            print(json_dumps({"ok": True, "tree": tree}, indent=2, sort_keys=True))
            return 0

        if command == "package-add-inner":
            tree = h.add_inner_package(args.outer, args.inner, custodian=args.custodian)
            print(json_dumps({"ok": True, "tree": tree}, indent=2, sort_keys=True))
            return 0

        if command == "package-remove-inner":
            tree = h.remove_inner_package(args.outer, args.inner, custodian=args.custodian)
            print(json_dumps({"ok": True, "tree": tree}, indent=2, sort_keys=True))
            return 0

        if command == "seal":
            out = h.seal_package(args.package, args.seal, operator=args.operator)
            print(json_dumps({"ok": True, "seal": out["seal"], "package": out["package"]},
                             indent=2, sort_keys=True))
            return 0

        if command == "break":
            out = h.report_seal_broken(
                seal_no=args.seal, package_id=args.package, waybill_id=args.waybill,
                operator=args.operator, reason=args.reason,
            )
            print(json_dumps({"ok": True, "break": out}, indent=2, sort_keys=True))
            return 0

        if command == "unseal":
            out = h.unseal_package(args.package, operator=args.operator, reason=args.reason)
            print(json_dumps({"ok": True, "break": out}, indent=2, sort_keys=True))
            return 0

        if command == "ship":
            payload = _read_json_arg(args.payload_file, args.payload_json)
            result = h.ship(ShipmentRequest.coerce(payload))
            print(json_dumps({"ok": True, "shipment": result}, indent=2, sort_keys=True))
            return 0

        if command == "receive":
            payload = _read_json_arg(args.payload_file, args.payload_json)
            result = h.receive(ReceiptRequest.coerce(payload))
            print(json_dumps({"ok": True, "receipt": result}, indent=2, sort_keys=True))
            return 0

        if command == "waybill-show":
            print(json_dumps({"ok": True, "waybill": h.waybill_view(args.waybill)},
                             indent=2, sort_keys=True))
            return 0

        if command == "waybills":
            waybills = h.list_waybills()
            print(json_dumps({"ok": True, "waybills": waybills, "count": len(waybills)},
                             indent=2, sort_keys=True))
            return 0

        if command == "operation-show":
            print(json_dumps({"ok": True, "operation": h.get_operation(args.op)},
                             indent=2, sort_keys=True))
            return 0

        if command == "operations":
            print(json_dumps({"ok": True, "operations": h.list_operations(args.kind)},
                             indent=2, sort_keys=True))
            return 0

        if command == "overview":
            print(json_dumps({"ok": True, "overview": h.overview()}, indent=2, sort_keys=True))
            return 0

        if command == "recover":
            report = h.recover()
            print(json_dumps({"ok": report["ok"], "recovery": report}, indent=2, sort_keys=True))
            return 0 if report.get("ok") else 1

        raise SystemExit(f"unknown handover command {command!r}")
    except HandoverError as exc:
        print(json_dumps(_handover_error_payload(exc), indent=2, sort_keys=True), file=sys.stderr)
        return 2


# Material batches, treatment usage, recalls and disposition (材料批次召回)
# ---------------------------------------------------------------------------

def _materials_error_payload(exc: MaterialsError) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": {"type": type(exc).__name__, "message": str(exc)}}
    reasons = getattr(exc, "reasons", None)
    if reasons:
        payload["error"]["reasons"] = reasons
    return payload


def _load_json_source(file_path: str | None, inline: str | None, what: str) -> Any:
    if file_path:
        return json.loads(Path(file_path).read_text(encoding="utf-8"))
    if inline:
        return json.loads(inline)
    raise SystemExit(f"{what} input requires --file or --json")


def _emit(payload: dict[str, Any], *, ok: bool = True, code: int = 0) -> int:
    print(json_dumps(payload, indent=2, sort_keys=True))
    return code if ok else 2


def cmd_materials(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    m = station.materials
    command = args.materials_command
    try:
        if command in ("register", "batch-register"):
            weight = args.weight_mg
            if weight is None and args.weight_file:
                data = json.loads(Path(args.weight_file).read_text(encoding="utf-8"))
                weight = data.get("weight_mg") if isinstance(data, Mapping) else data
            if weight is None:
                raise SystemExit("batch registration requires --weight-mg or --weight-file")
            out = m.register_batch(
                args.batch, weight, material=args.material, note=args.note,
                operation_id=args.op, registered_by=args.operator,
            )
            return _emit({"ok": True, **out})

        if command == "balance":
            return _emit({"ok": True, "batch": m.batch_balance(args.batch)})

        if command == "batches":
            batches = m.list_batches()
            return _emit({"ok": True, "batches": batches, "count": len(batches)})

        if command == "mix":
            payload = _load_json_source(args.inputs_file, args.inputs_json, "mix inputs")
            out = m.mix_batches(
                payload, output_batch_id=args.output, material=args.material,
                note=args.note, operator=args.operator, operation_id=args.op,
            )
            return _emit({"ok": True, **out})

        if command == "record-usage":
            payload = _load_json_source(args.usage_file, args.usage_json, "usage detail")
            out = m.record_usage(
                args.barcode, payload, treatment_id=args.treatment,
                repair_id=args.repair, operator=args.operator,
                operation_id=args.op, note=args.note,
            )
            return _emit({"ok": True, **out})

        if command == "correct-usage":
            payload = _load_json_source(args.usage_file, args.usage_json, "usage detail")
            out = m.correct_usage(
                args.treatment, args.expected_version, payload,
                operator=args.operator, operation_id=args.op, note=args.note,
            )
            return _emit({"ok": True, **out})

        if command == "treatment-show":
            return _emit({"ok": True, "treatment": m.get_treatment(args.treatment)})

        if command == "batch-lineage":
            return _emit({"ok": True, "lineage": m.batch_lineage(args.batch)})

        if command == "treatments":
            treatments = m.list_treatments(barcode=args.barcode)
            return _emit({"ok": True, "treatments": treatments, "count": len(treatments)})

        if command == "volume-show":
            return _emit({"ok": True, "volume": m.volume_material_view(args.barcode)})

        if command == "recall-open":
            out = m.open_recall(
                args.batch, recall_id=args.recall, reason=args.reason,
                opened_by=args.manager, operation_id=args.op,
            )
            return _emit({"ok": True, **out})

        if command == "recall-show":
            return _emit({"ok": True, "impact": m.recall_impact(args.recall)})

        if command == "recalls":
            recalls = m.list_recalls()
            return _emit({"ok": True, "recalls": recalls, "count": len(recalls)})

        if command == "recall-close":
            return _emit({"ok": True, **m.close_recall(args.recall, operator=args.manager)})

        if command == "confirm-disposition":
            if args.payload_file or args.payload_json:
                payload = _load_json_source(args.payload_file, args.payload_json, "confirmation")
                if not isinstance(payload, Mapping):
                    raise SystemExit("confirmation payload must be a JSON object")
            else:
                payload = {}
            if args.recall:
                payload.setdefault("recall_id", args.recall)
            if args.barcode:
                payload.setdefault("barcode", args.barcode)
            if args.hit:
                payload["hits"] = [
                    {
                        "treatment_id": item.rsplit("@", 1)[0],
                        "version": int(item.rsplit("@", 1)[1]),
                    }
                    for item in args.hit
                ]
            if args.party:
                payload.setdefault("party", args.party)
            if args.op:
                payload.setdefault("operation_id", args.op)
            payload.setdefault("operator", args.operator)
            if args.note:
                payload.setdefault("note", args.note)
            out = m.confirm_disposition(RecallDispositionConfirmation.coerce(payload))
            return _emit({"ok": True, **out})

        if command == "overview":
            return _emit({"ok": True, "overview": m.overview()})

        if command == "recover":
            report = m.recover()
            return _emit({"ok": report["ok"], "recovery": report}, ok=report.get("ok", False))

        raise SystemExit(f"unknown materials command {command!r}")
    except MaterialsError as exc:
        print(json_dumps(_materials_error_payload(exc), indent=2, sort_keys=True), file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="capture-station",
        description="Paper restoration portable capture station simulator",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_submit = sub.add_parser("submit", help="submit one repair's photos")
    _add_storage_args(p_submit)
    p_submit.add_argument("--operation", required=True)
    p_submit.add_argument("--repair", required=True)
    p_submit.add_argument("--pages", default="front:2,back:2", help="e.g. front:3,back:2")
    p_submit.add_argument("--per-page", type=int, default=2)
    p_submit.add_argument("--size", type=int, default=64)
    p_submit.add_argument("--seed", default="cli")
    p_submit.add_argument("--client", default="cli-capture")
    p_submit.add_argument("--fault-point", help="inject a process-exit at this FaultPoints name")
    p_submit.add_argument(
        "--photos-json",
        help="optional manifest JSON with explicit per-photo {page,sequence,seed[,size]} "
        "test bytes; overrides --pages/--seed byte generation",
    )
    p_submit.set_defaults(func=cmd_submit)

    p_recover = sub.add_parser("recover", help="reconcile tickets and leases after reboot")
    _add_storage_args(p_recover)
    p_recover.set_defaults(func=cmd_recover)

    p_lease = sub.add_parser("lease", help="issue a durable read credential")
    _add_storage_args(p_lease)
    p_lease.add_argument("--repair", required=True)
    p_lease.add_argument("--version", type=int)
    p_lease.add_argument("--holder", default="reader")
    p_lease.add_argument("--credential-out")
    p_lease.set_defaults(func=cmd_lease)

    p_read = sub.add_parser("read", help="resume a credential and read a photo")
    _add_storage_args(p_read)
    cred = p_read.add_mutually_exclusive_group(required=True)
    cred.add_argument("--credential-json")
    cred.add_argument("--credential-file")
    p_read.add_argument("--page")
    p_read.add_argument("--sequence", type=int)
    p_read.add_argument("--output")
    p_read.set_defaults(func=cmd_read)

    p_withdraw = sub.add_parser("withdraw", help="manually withdraw an old version")
    _add_storage_args(p_withdraw)
    p_withdraw.add_argument("--repair", required=True)
    p_withdraw.add_argument("--version", type=int, required=True)
    p_withdraw.add_argument("--reason", default="manual withdrawal")
    p_withdraw.add_argument("--operator", default="restoration-operator")
    p_withdraw.set_defaults(func=cmd_withdraw)

    p_release = sub.add_parser("release", help="release a read credential")
    _add_storage_args(p_release)
    cred2 = p_release.add_mutually_exclusive_group(required=True)
    cred2.add_argument("--credential-json")
    cred2.add_argument("--credential-file")
    p_release.set_defaults(func=cmd_release)

    p_gc = sub.add_parser("gc", help="reclaim withdrawn groups with no active lease")
    _add_storage_args(p_gc)
    p_gc.add_argument("--dry-run", action="store_true")
    p_gc.set_defaults(func=cmd_gc)

    p_fault = sub.add_parser("fault-matrix", help="run the deterministic power-failure matrix")
    p_fault.add_argument("--output")
    p_fault.add_argument("--full-json", action="store_true")
    p_fault.set_defaults(func=cmd_fault_matrix)

    # ------------------------------------------------------------------
    # qc: dual-review quality inspection workflow
    # ------------------------------------------------------------------
    p_qc = sub.add_parser("qc", help="dual-review QC orders, batches, rounds and acceptance")
    qc_sub = p_qc.add_subparsers(dest="qc_command", required=True)

    p_qc_create = qc_sub.add_parser("create", help="open a QC order on a version")
    _add_storage_args(p_qc_create)
    p_qc_create.add_argument("--repair", required=True)
    p_qc_create.add_argument("--version", type=int, required=True)
    p_qc_create.add_argument(
        "--reviewer", action="append", required=True,
        help="one designated reviewer; pass twice with two different names",
    )
    p_qc_create.add_argument("--order-id", help="stable order id (generated if omitted)")
    p_qc_create.add_argument("--assignments-file", help="JSON list/{assignments}: slot_no/page/sequence")
    p_qc_create.add_argument("--created-by", default="admin")
    p_qc_create.set_defaults(func=cmd_qc)

    p_qc_list = qc_sub.add_parser("list", help="list QC orders")
    _add_storage_args(p_qc_list)
    p_qc_list.add_argument("--repair")
    p_qc_list.set_defaults(func=cmd_qc)

    p_qc_show = qc_sub.add_parser("show", help="show one order's slot states and history")
    _add_storage_args(p_qc_show)
    p_qc_show.add_argument("--order", required=True)
    p_qc_show.set_defaults(func=cmd_qc)

    p_qc_submit = qc_sub.add_parser("submit", help="merge one reviewer's judgment batch")
    _add_storage_args(p_qc_submit)
    p_qc_submit.add_argument("--order", required=True)
    p_qc_submit.add_argument("--reviewer")
    p_qc_submit.add_argument("--round", type=int)
    p_qc_submit.add_argument("--batch-id")
    batch_source = p_qc_submit.add_mutually_exclusive_group(required=True)
    batch_source.add_argument("--items-file", help="JSON batch envelope or items list")
    batch_source.add_argument("--items-json", help="inline JSON batch envelope or items list")
    p_qc_submit.set_defaults(func=cmd_qc)

    p_qc_advance = qc_sub.add_parser("advance", help="adopt a higher re-shoot version")
    _add_storage_args(p_qc_advance)
    p_qc_advance.add_argument("--order", required=True)
    p_qc_advance.add_argument("--version", type=int, required=True)
    mapping_source = p_qc_advance.add_mutually_exclusive_group(required=True)
    mapping_source.add_argument("--mapping-file", help="JSON mapping list/{mapping}")
    mapping_source.add_argument("--mapping-json", help="inline JSON mapping")
    p_qc_advance.add_argument("--operator", default="admin")
    p_qc_advance.set_defaults(func=cmd_qc)

    p_qc_release = qc_sub.add_parser("release", help="validate gate and issue the acceptance doc")
    _add_storage_args(p_qc_release)
    p_qc_release.add_argument("--order", required=True)
    p_qc_release.add_argument("--operator", default="admin")
    p_qc_release.set_defaults(func=cmd_qc)

    p_qc_acc = qc_sub.add_parser("acceptance", help="print a fixed acceptance document")
    _add_storage_args(p_qc_acc)
    p_qc_acc.add_argument("--acceptance-id", required=True)
    p_qc_acc.set_defaults(func=cmd_qc)

    p_qc_ev = qc_sub.add_parser("evidence", help="read original evidence bytes by acceptance id")
    _add_storage_args(p_qc_ev)
    p_qc_ev.add_argument("--acceptance-id", required=True)
    evidence_sel = p_qc_ev.add_mutually_exclusive_group(required=True)
    evidence_sel.add_argument("--evidence-id", help="e.g. EV-R2-S0003")
    evidence_sel.add_argument("--judgment", help="judgment id whose reviewed photo to read")
    evidence_sel.add_argument("--round", type=int, help="with --slot: round number")
    p_qc_ev.add_argument("--slot", type=int, help="with --round: slot number")
    p_qc_ev.add_argument("--output", help="write bytes to this file instead of printing metadata")
    p_qc_ev.set_defaults(func=cmd_qc)

    p_qc_verify = qc_sub.add_parser(
        "verify-acceptance", help="read and hash every evidence entry of an acceptance"
    )
    _add_storage_args(p_qc_verify)
    p_qc_verify.add_argument("--acceptance-id", required=True)
    p_qc_verify.set_defaults(func=cmd_qc)

    p_qc_order_ev = qc_sub.add_parser(
        "order-evidence", help="read one preserved round/slot photo of an open order"
    )
    _add_storage_args(p_qc_order_ev)
    p_qc_order_ev.add_argument("--order", required=True)
    p_qc_order_ev.add_argument("--round", type=int, required=True)
    p_qc_order_ev.add_argument("--slot", type=int, required=True)
    p_qc_order_ev.add_argument("--output", help="write bytes to this file instead of metadata")
    p_qc_order_ev.set_defaults(func=cmd_qc)

    p_qc_rec = qc_sub.add_parser("recover", help="reconcile QC tickets and sweep leftovers")
    _add_storage_args(p_qc_rec)
    p_qc_rec.set_defaults(func=cmd_qc)

    # ------------------------------------------------------------------
    # materials: adhesive batches, treatment usage, recalls and disposition
    # ------------------------------------------------------------------
    p_mat = sub.add_parser(
        "materials", help="修复浆糊 batches, treatment usage, recall and disposition"
    )
    mat_sub = p_mat.add_subparsers(dest="materials_command", required=True)

    # -- material batches -------------------------------------------------

    p_mat_reg = mat_sub.add_parser(
        "batch-register", aliases=["register"], help="登记领入的原料批号"
    )
    _add_storage_args(p_mat_reg)
    p_mat_reg.add_argument("--batch", required=True, help="new batch id")
    p_mat_add = p_mat_reg.add_mutually_exclusive_group(required=True)
    p_mat_add.add_argument("--weight-mg", type=int, help="initial weight in integer milligrams")
    p_mat_add.add_argument("--weight-file", help="JSON {'weight_mg': N}")
    p_mat_reg.add_argument("--material")
    p_mat_reg.add_argument("--note")
    p_mat_reg.add_argument("--operator", default="studio-storekeeper")
    p_mat_reg.add_argument("--op", help="stable operation id for idempotent replay")
    p_mat_reg.set_defaults(func=cmd_materials, weight_mg=None)

    p_mat_lin = mat_sub.add_parser(
        "batch-lineage", help="show a batch's inputs, sources and downstream use"
    )
    _add_storage_args(p_mat_lin)
    p_mat_lin.add_argument("--batch", required=True)
    p_mat_lin.set_defaults(func=cmd_materials)

    p_mat_bal = mat_sub.add_parser("balance", help="show one batch's current balance")
    _add_storage_args(p_mat_bal)
    p_mat_bal.add_argument("--batch", required=True)
    p_mat_bal.set_defaults(func=cmd_materials)

    p_mat_list = mat_sub.add_parser("batches", help="list all batches and balances")
    _add_storage_args(p_mat_list)
    p_mat_list.set_defaults(func=cmd_materials)

    p_mat_mix = mat_sub.add_parser("mix", help="mix inputs into a brand-new batch")
    _add_storage_args(p_mat_mix)
    p_mat_mix.add_argument("--output", help="output batch id (generated if omitted)")
    p_mat_mix.add_argument("--inputs-file", help="JSON list/{batch_id: amount_mg}")
    p_mat_mix.add_argument("--inputs-json", help="inline JSON inputs")
    p_mat_mix.add_argument("--material")
    p_mat_mix.add_argument("--note")
    p_mat_mix.add_argument("--operator", default="studio-mixer")
    p_mat_mix.add_argument("--op")
    p_mat_mix.set_defaults(func=cmd_materials)

    p_mat_rec = mat_sub.add_parser("record-usage", help="record one treatment's usage detail")
    _add_storage_args(p_mat_rec)
    p_mat_rec.add_argument("--barcode", required=True)
    p_mat_rec.add_argument("--treatment", help="treatment id (generated if omitted)")
    p_mat_rec.add_argument("--repair")
    p_mat_rec.add_argument("--usage-file", help="JSON list/{batch_id: amount_mg}")
    p_mat_rec.add_argument("--usage-json", help="inline JSON usage")
    p_mat_rec.add_argument("--note")
    p_mat_rec.add_argument("--operator", default="restoration-operator")
    p_mat_rec.add_argument("--op")
    p_mat_rec.set_defaults(func=cmd_materials)

    p_mat_cor = mat_sub.add_parser("correct-usage", help="replace a treatment's current usage detail")
    _add_storage_args(p_mat_cor)
    p_mat_cor.add_argument("--treatment", required=True)
    p_mat_cor.add_argument("--expected-version", type=int, required=True)
    p_mat_cor.add_argument("--usage-file")
    p_mat_cor.add_argument("--usage-json")
    p_mat_cor.add_argument("--note")
    p_mat_cor.add_argument("--operator", default="restoration-operator")
    p_mat_cor.add_argument("--op")
    p_mat_cor.set_defaults(func=cmd_materials)

    p_mat_trt = mat_sub.add_parser("treatment-show", help="show a treatment and its versions")
    _add_storage_args(p_mat_trt)
    p_mat_trt.add_argument("--treatment", required=True)
    p_mat_trt.set_defaults(func=cmd_materials)

    p_mat_trts = mat_sub.add_parser("treatments", help="list treatments (optionally by barcode)")
    _add_storage_args(p_mat_trts)
    p_mat_trts.add_argument("--barcode")
    p_mat_trts.set_defaults(func=cmd_materials)

    p_mat_vol = mat_sub.add_parser("volume-show", help="one volume's current usage and open recall hits")
    _add_storage_args(p_mat_vol)
    p_mat_vol.add_argument("--barcode", required=True)
    p_mat_vol.set_defaults(func=cmd_materials)

    p_mat_ro = mat_sub.add_parser("recall-open", help="open a recall on any registered batch")
    _add_storage_args(p_mat_ro)
    p_mat_ro.add_argument("--batch", required=True)
    p_mat_ro.add_argument("--recall", help="recall id (generated if omitted)")
    p_mat_ro.add_argument("--reason")
    p_mat_ro.add_argument("--manager", default="studio-manager", help="responsible manager id")
    p_mat_ro.add_argument("--op")
    p_mat_ro.set_defaults(func=cmd_materials)

    p_mat_rs = mat_sub.add_parser("recall-show", help="affected volumes, paths, custody and dispositions")
    _add_storage_args(p_mat_rs)
    p_mat_rs.add_argument("--recall", required=True)
    p_mat_rs.set_defaults(func=cmd_materials)

    p_mat_rl = mat_sub.add_parser("recalls", help="list recalls")
    _add_storage_args(p_mat_rl)
    p_mat_rl.set_defaults(func=cmd_materials)

    p_mat_rc = mat_sub.add_parser("recall-close", help="close a recall")
    _add_storage_args(p_mat_rc)
    p_mat_rc.add_argument("--recall", required=True)
    p_mat_rc.add_argument("--manager", default="studio-manager")
    p_mat_rc.set_defaults(func=cmd_materials)

    p_mat_cd = mat_sub.add_parser(
        "confirm-disposition", help="custodian confirms one recall's disposition for a volume"
    )
    _add_storage_args(p_mat_cd)
    p_mat_cd.add_argument("--recall")
    p_mat_cd.add_argument("--barcode")
    p_mat_cd.add_argument(
        "--hit", action="append",
        help="one checked hit as treatment_id@version; repeat for every current hit",
    )
    p_mat_cd.add_argument("--party", help="confirming party (defaults to current custodian)")
    p_mat_cd.add_argument("--operator", default="local-entry")
    p_mat_cd.add_argument("--note")
    p_mat_cd.add_argument("--op")
    p_mat_cd.add_argument("--payload-file")
    p_mat_cd.add_argument("--payload-json")
    p_mat_cd.set_defaults(func=cmd_materials)

    p_mat_ov = mat_sub.add_parser("overview", help="counts, open recalls and pending dispositions")
    _add_storage_args(p_mat_ov)
    p_mat_ov.set_defaults(func=cmd_materials)

    p_mat_recov = mat_sub.add_parser("recover", help="validate the material ledger after restart")
    _add_storage_args(p_mat_recov)
    p_mat_recov.set_defaults(func=cmd_materials)

    # ------------------------------------------------------------------
    # handover: physical paper volumes, boxes, seals, waybills and receipt
    # ------------------------------------------------------------------
    p_ho = sub.add_parser(
        "handover",
        help="physical paper handover: studio packing, carrier shipment, library receipt",
    )
    ho_sub = p_ho.add_subparsers(dest="handover_command", required=True)

    p_ho_party = ho_sub.add_parser("party-register", help="register a simulated role party")
    _add_storage_args(p_ho_party)
    p_ho_party.add_argument("--party", required=True, help="party id, e.g. STUDIO-MAIN")
    p_ho_party.add_argument("--role", required=True,
                            choices=["studio", "carrier", "library", "other"],
                            help="studio=工作室, carrier=承运人, library=接收馆")
    p_ho_party.add_argument("--name", help="display name (may be Chinese)")
    p_ho_party.set_defaults(func=cmd_handover)

    p_ho_parties = ho_sub.add_parser("parties", help="list registered parties")
    _add_storage_args(p_ho_parties)
    p_ho_parties.set_defaults(func=cmd_handover)

    p_ho_vol_reg = ho_sub.add_parser("volume-register", help="register one physical volume by barcode")
    _add_storage_args(p_ho_vol_reg)
    p_ho_vol_reg.add_argument("--barcode", required=True)
    p_ho_vol_reg.add_argument("--repair", required=True, help="corresponding repair id (修补编号)")
    p_ho_vol_reg.add_argument("--custodian", required=True, help="initial custodian party id")
    p_ho_vol_reg.add_argument("--suspended", action="store_true", help="register already suspended")
    p_ho_vol_reg.add_argument("--reason")
    p_ho_vol_reg.set_defaults(func=cmd_handover)

    p_ho_vol_show = ho_sub.add_parser("volume-show", help="show one volume's custodian and suspension")
    _add_storage_args(p_ho_vol_show)
    p_ho_vol_show.add_argument("--barcode", required=True)
    p_ho_vol_show.set_defaults(func=cmd_handover)

    p_ho_vol_list = ho_sub.add_parser("volumes", help="list volumes with filters")
    _add_storage_args(p_ho_vol_list)
    p_ho_vol_list.add_argument("--repair")
    p_ho_vol_list.add_argument("--custodian")
    filt = p_ho_vol_list.add_mutually_exclusive_group()
    filt.add_argument("--suspended", action="store_true")
    filt.add_argument("--unsuspended", action="store_true")
    p_ho_vol_list.set_defaults(func=cmd_handover)

    p_ho_susp = ho_sub.add_parser("suspend", help="custodian suspends a volume's release")
    _add_storage_args(p_ho_susp)
    p_ho_susp.add_argument("--barcode", required=True)
    p_ho_susp.add_argument("--actor", help="acting custodian id (defaults to current custodian)")
    p_ho_susp.add_argument("--reason", default="suspension registered")
    p_ho_susp.set_defaults(func=cmd_handover)

    p_ho_resume = ho_sub.add_parser("resume", help="custodian clears a volume suspension")
    _add_storage_args(p_ho_resume)
    p_ho_resume.add_argument("--barcode", required=True)
    p_ho_resume.add_argument("--actor")
    p_ho_resume.add_argument("--reason")
    p_ho_resume.set_defaults(func=cmd_handover)

    p_ho_pkg_create = ho_sub.add_parser("package-create", help="create an inner box or outer box")
    _add_storage_args(p_ho_pkg_create)
    p_ho_pkg_create.add_argument("--package", required=True, help="package id")
    p_ho_pkg_create.add_argument("--kind", required=True, choices=["inner", "outer"],
                                 help="inner=内盒, outer=外箱")
    p_ho_pkg_create.add_argument("--custodian", required=True)
    p_ho_pkg_create.set_defaults(func=cmd_handover)

    p_ho_pkg_show = ho_sub.add_parser("package-show", help="show a package containment tree")
    _add_storage_args(p_ho_pkg_show)
    p_ho_pkg_show.add_argument("--package", required=True)
    p_ho_pkg_show.set_defaults(func=cmd_handover)

    p_ho_pkg_list = ho_sub.add_parser("packages", help="list packages")
    _add_storage_args(p_ho_pkg_list)
    p_ho_pkg_list.add_argument("--kind", choices=["inner", "outer"])
    p_ho_pkg_list.add_argument("--custodian")
    pkg_filt = p_ho_pkg_list.add_mutually_exclusive_group()
    pkg_filt.add_argument("--sealed", action="store_true")
    pkg_filt.add_argument("--unsealed", action="store_true")
    p_ho_pkg_list.set_defaults(func=cmd_handover)

    p_ho_add_vol = ho_sub.add_parser("package-add-volume", help="put a volume into a package")
    _add_storage_args(p_ho_add_vol)
    p_ho_add_vol.add_argument("--package", required=True)
    p_ho_add_vol.add_argument("--barcode", required=True)
    p_ho_add_vol.add_argument("--custodian", required=True)
    p_ho_add_vol.set_defaults(func=cmd_handover)

    p_ho_rm_vol = ho_sub.add_parser("package-remove-volume", help="take a volume out of an open package")
    _add_storage_args(p_ho_rm_vol)
    p_ho_rm_vol.add_argument("--package", required=True)
    p_ho_rm_vol.add_argument("--barcode", required=True)
    p_ho_rm_vol.add_argument("--custodian", required=True)
    p_ho_rm_vol.set_defaults(func=cmd_handover)

    p_ho_add_inner = ho_sub.add_parser("package-add-inner", help="put an inner box into an outer box")
    _add_storage_args(p_ho_add_inner)
    p_ho_add_inner.add_argument("--outer", required=True)
    p_ho_add_inner.add_argument("--inner", required=True)
    p_ho_add_inner.add_argument("--custodian", required=True)
    p_ho_add_inner.set_defaults(func=cmd_handover)

    p_ho_rm_inner = ho_sub.add_parser("package-remove-inner", help="take an inner box out of an outer")
    _add_storage_args(p_ho_rm_inner)
    p_ho_rm_inner.add_argument("--outer", required=True)
    p_ho_rm_inner.add_argument("--inner", required=True)
    p_ho_rm_inner.add_argument("--custodian", required=True)
    p_ho_rm_inner.set_defaults(func=cmd_handover)

    p_ho_seal = ho_sub.add_parser("seal", help="seal a package with a new unique seal number")
    _add_storage_args(p_ho_seal)
    p_ho_seal.add_argument("--package", required=True)
    p_ho_seal.add_argument("--seal", required=True, help="globally unique seal number (封签号)")
    p_ho_seal.add_argument("--operator", default="studio-clerk")
    p_ho_seal.set_defaults(func=cmd_handover)

    p_ho_break = ho_sub.add_parser("break", help="register a seal break (does not move custody)")
    _add_storage_args(p_ho_break)
    break_sel = p_ho_break.add_mutually_exclusive_group(required=True)
    break_sel.add_argument("--seal", help="seal number to break")
    break_sel.add_argument("--package", help="package whose current seal to break")
    p_ho_break.add_argument("--waybill", help="waybill id when breaking during receipt scanning")
    p_ho_break.add_argument("--operator", default="local-entry")
    p_ho_break.add_argument("--reason")
    p_ho_break.set_defaults(func=cmd_handover)

    p_ho_unseal = ho_sub.add_parser("unseal", help="sender-side break before repacking")
    _add_storage_args(p_ho_unseal)
    p_ho_unseal.add_argument("--package", required=True)
    p_ho_unseal.add_argument("--operator", default="studio-clerk")
    p_ho_unseal.add_argument("--reason")
    p_ho_unseal.set_defaults(func=cmd_handover)

    p_ho_ship = ho_sub.add_parser("ship", help="ship sealed packages to a carrier and receiver")
    _add_storage_args(p_ho_ship)
    ship_src = p_ho_ship.add_mutually_exclusive_group(required=True)
    ship_src.add_argument("--payload-file", help="shipment JSON (operation_id/sender/carrier/receiver/packages/volume_acceptances)")
    ship_src.add_argument("--payload-json", help="inline shipment JSON")
    p_ho_ship.set_defaults(func=cmd_handover)

    p_ho_receive = ho_sub.add_parser("receive", help="receive scans against a waybill")
    _add_storage_args(p_ho_receive)
    recv_src = p_ho_receive.add_mutually_exclusive_group(required=True)
    recv_src.add_argument("--payload-file", help="receipt JSON (operation_id/waybill_id/operator/scans)")
    recv_src.add_argument("--payload-json", help="inline receipt JSON")
    p_ho_receive.set_defaults(func=cmd_handover)

    p_ho_wb_show = ho_sub.add_parser("waybill-show", help="show manifest, break/receipt records, delivered/outstanding")
    _add_storage_args(p_ho_wb_show)
    p_ho_wb_show.add_argument("--waybill", required=True)
    p_ho_wb_show.set_defaults(func=cmd_handover)

    p_ho_wb_list = ho_sub.add_parser("waybills", help="list waybills")
    _add_storage_args(p_ho_wb_list)
    p_ho_wb_list.set_defaults(func=cmd_handover)

    p_ho_op_show = ho_sub.add_parser("operation-show", help="show an idempotent shipment/receipt operation ticket")
    _add_storage_args(p_ho_op_show)
    p_ho_op_show.add_argument("--op", required=True)
    p_ho_op_show.set_defaults(func=cmd_handover)

    p_ho_ops = ho_sub.add_parser("operations", help="list handover operation ledgers")
    _add_storage_args(p_ho_ops)
    p_ho_ops.add_argument("--kind", choices=["shipment", "receipt"])
    p_ho_ops.set_defaults(func=cmd_handover)

    p_ho_overview = ho_sub.add_parser("overview", help="counts and open waybills")
    _add_storage_args(p_ho_overview)
    p_ho_overview.set_defaults(func=cmd_handover)

    p_ho_rec = ho_sub.add_parser("recover", help="reconcile handover tickets after restart")
    _add_storage_args(p_ho_rec)
    p_ho_rec.set_defaults(func=cmd_handover)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BrokenPipeError:
        return 0
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
