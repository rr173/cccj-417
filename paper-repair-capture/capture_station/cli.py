"""Command-line interface for the capture station and fault simulator."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .fault_sim import run_all as run_fault_matrix
from .faults import FaultController
from .model import ReadCredential, SubmitRequest, json_dumps
from .station import CaptureStation
from .testing import deterministic_photo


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


def cmd_submit(args: argparse.Namespace) -> int:
    fault = None
    if args.fault_point:
        fault = FaultController(triggers={args.fault_point: "process_exit"})
    station = CaptureStation(args.archive_dir, args.ticket_dir, fault=fault)
    request = build_request(args)
    result = station.submit_repair(request)
    print(json_dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0


def cmd_recover(args: argparse.Namespace) -> int:
    station = CaptureStation(args.archive_dir, args.ticket_dir)
    report = station.recover()
    print(json_dumps(report.to_dict(), indent=2, sort_keys=True))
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
