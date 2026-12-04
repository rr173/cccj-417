#!/usr/bin/env python3
"""End-to-end physical handover workflow driven by real CLI processes.

This is the re-runnable local entry for the three simulated roles on top of
the existing capture station:

  * 工作室 STUDIO registers barcodes/repairs, packs inner boxes and outer
    boxes, seals them with unique seals and ships waybill WB-2026-001 with
    one formally QC-released acceptance per volume;
  * 承运人 CARRIER takes the whole batch, suspends a moisture-risk volume
    in transit (the suspension follows the book);
  * 接收馆 LIBRARY scans the waybill: wrong waybill / wrong seal / scanning
    a book inside a still-sealed box are rejected; a whole sealed outer is
    received; a seal break is registered (custody unchanged); an exposed
    sealed inner is received whole; the suspended loose book is received
    individually with its hold preserved;
  * the library clears the hold, repacks the received book into a new box
    and re-ships it (WB-2026-002) while WB-2026-001 still has two
    outstanding barcodes; the old waybill's frozen history is checked;
  * ``cli recover`` plus fresh CLI queries prove restart durability; the
    remaining two books are received later and the first waybill closes;
  * two real processes race to ship the same package under different
    operation ids: exactly one wins (the volume can never be on two open
    shipments);
  * shipment/receipt operation ids are replayed idempotently and reject
    changed content.

The script bootstraps the original photo/QC service in-process only to
produce the released acceptance sheets (ACC-...); every handover business
operation runs as a separate ``python -m capture_station.cli handover``
process against the same directories.  Progress goes to stderr; the final
JSON report goes to stdout.  Exit code 0 means every assertion held.

Usage:
    python3 scripts/handover_workflow_check.py [--root runtime/handover-workflow]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from capture_station import CaptureStation, PhotoInput, SubmitRequest, test_bytes  # noqa: E402

SIZE = 32
COORDS = (("front", 1), ("front", 2), ("back", 1), ("back", 2))
SLOTS = [
    {"slot_no": i, "page": page, "sequence": seq}
    for i, (page, seq) in enumerate(COORDS, start=1)
]

STUDIO = "STUDIO"
CARRIER = "CARRIER"
LIBRARY = "LIBRARY"
CARRIER2 = "CARRIER2"
LIBRARY2 = "LIBRARY2"
WB1 = "WB-2026-001"
WB2 = "WB-2026-002"


def env() -> dict[str, str]:
    result = dict(os.environ)
    result["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + result["PYTHONPATH"] if result.get("PYTHONPATH") else ""
    )
    return result


def run_cli(root: Path, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        "-m",
        "capture_station.cli",
        *args,
        "--archive-dir",
        str(root / "photo-archive"),
        "--ticket-dir",
        str(root / "ticket-files"),
    ]
    return subprocess.run(
        cmd, cwd=ROOT, env=env(), text=True, capture_output=True, timeout=timeout
    )


def run_cli_popen(root: Path, *args: str) -> subprocess.Popen[str]:
    cmd = [
        sys.executable,
        "-m",
        "capture_station.cli",
        *args,
        "--archive-dir",
        str(root / "photo-archive"),
        "--ticket-dir",
        str(root / "ticket-files"),
    ]
    return subprocess.Popen(
        cmd, cwd=ROOT, env=env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def cli_json(root: Path, *args: str) -> dict:
    proc = run_cli(root, *args)
    if proc.returncode != 0:
        raise AssertionError(
            f"CLI {' '.join(args[:5])} failed rc={proc.returncode}\n"
            f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-2000:]}"
        )
    return json.loads(proc.stdout)


def cli_reject(root: Path, *args: str) -> dict:
    """Run a CLI command expected to fail with the structured handover error."""
    proc = run_cli(root, *args)
    if proc.returncode == 0:
        raise AssertionError(f"expected rejection but CLI succeeded: {' '.join(args[:5])}\n{proc.stdout[-1000:]}")
    try:
        return json.loads(proc.stderr)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"expected JSON error on stderr for {' '.join(args[:5])}, got rc={proc.returncode}\n"
            f"stderr={proc.stderr[-2000:]}\nstdout={proc.stdout[-1000:]}"
        ) from exc


def write_json(path: Path, payload) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def bootstrap_acceptances(root: Path) -> dict[str, str]:
    """Create four repairs with fully released QC acceptance sheets via the
    original capture/QC service (photo evidence stays in that service)."""
    station = CaptureStation(root / "photo-archive", root / "ticket-files")
    acceptances: dict[str, str] = {}
    for repair, order in [
        ("R-HO-A", "QC-HO-A"),
        ("R-HO-B", "QC-HO-B"),
        ("R-HO-C", "QC-HO-C"),
        ("R-HO-D", "QC-HO-D"),
    ]:
        photos = [
            PhotoInput(
                page=page,
                sequence=seq,
                data=test_bytes(f"handover-wf:{repair}:{page}:{seq}", SIZE),
            )
            for page, seq in COORDS
        ]
        station.submit_repair(
            SubmitRequest(
                operation_id=f"op-sub-{order}", repair_id=repair, photos=tuple(photos)
            )
        )
        station.create_qc_order(repair, 1, ["qc-alice", "qc-bob"], SLOTS, order_id=order)
        passes = [{"slot_no": i, "verdict": "pass"} for i in range(1, 5)]
        station.submit_qc_batch(order, "qc-alice", 1, passes, batch_id=f"B-{order}-A")
        station.submit_qc_batch(order, "qc-bob", 1, passes, batch_id=f"B-{order}-B")
        released = station.release_qc_order(order)
        acceptances[repair] = str(released["acceptance_id"])
    return acceptances


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    args = parser.parse_args()
    root = Path(args.root) if args.root else Path(tempfile.mkdtemp(prefix="handover-workflow-"))
    root.mkdir(parents=True, exist_ok=True)
    inbox = root / "inputs"
    inbox.mkdir(exist_ok=True)

    assertions: dict[str, bool] = {}

    def check(name: str, condition: bool, detail: str = "") -> None:
        assertions[name] = bool(condition)
        print(f"[handover] {'PASS' if condition else 'FAIL'}: {name} {detail}", file=sys.stderr)
        if not condition:
            raise AssertionError(f"assertion failed: {name} {detail}")

    try:
        # ---- 0. Original QC service produces released acceptance sheets ---
        acc = bootstrap_acceptances(root)
        check("acceptances_bootstrapped", all(v.startswith("ACC-QC-HO-") for v in acc.values()),
              json.dumps(acc, ensure_ascii=False))

        # ---- 1. Local entry simulates the three role parties -------------
        cli_json(root, "handover", "party-register", "--party", STUDIO, "--role", "studio",
                 "--name", "纸本修复工作室")
        cli_json(root, "handover", "party-register", "--party", CARRIER, "--role", "carrier",
                 "--name", "承运物流·甲")
        cli_json(root, "handover", "party-register", "--party", LIBRARY, "--role", "library",
                 "--name", "省图书馆接收馆")
        cli_json(root, "handover", "party-register", "--party", CARRIER2, "--role", "carrier",
                 "--name", "承运物流·乙")
        cli_json(root, "handover", "party-register", "--party", LIBRARY2, "--role", "library",
                 "--name", "市档案馆接收馆")

        # ---- 2. Register every physical volume with barcode + repair -----
        volumes = {
            "A1": "R-HO-A", "A2": "R-HO-A", "A3": "R-HO-A",
            "B1": "R-HO-B", "B2": "R-HO-B", "B3": "R-HO-B",
            "C1": "R-HO-C", "C2": "R-HO-C",
            "D1": "R-HO-D", "D2": "R-HO-D",
        }
        for barcode, repair in volumes.items():
            cli_json(root, "handover", "volume-register", "--barcode", barcode,
                     "--repair", repair, "--custodian", STUDIO)
        check("ten_volumes_registered",
              len(cli_json(root, "handover", "volumes")["volumes"]) == 10)

        # ---- 3. Studio packs the WB-1 tree ------------------------------
        # OUT-A(SEAL-OA) > IN-A(SEAL-IA): A1,A2 ; direct A3
        # OUT-B(SEAL-OB) > IN-B(SEAL-IB): B1,B2 ; direct B3
        # IN-C(SEAL-IC) standalone top-level: C1,C2
        for package, kind in [
            ("IN-A", "inner"), ("IN-B", "inner"), ("IN-C", "inner"),
            ("OUT-A", "outer"), ("OUT-B", "outer"),
            ("OUT-RACE", "outer"),
        ]:
            cli_json(root, "handover", "package-create", "--package", package,
                     "--kind", kind, "--custodian", STUDIO)

        def add_vol(package: str, barcode: str) -> None:
            cli_json(root, "handover", "package-add-volume", "--package", package,
                     "--barcode", barcode, "--custodian", STUDIO)

        add_vol("IN-A", "A1")
        add_vol("IN-A", "A2")
        add_vol("OUT-A", "A3")
        add_vol("IN-B", "B1")
        add_vol("IN-B", "B2")
        add_vol("OUT-B", "B3")
        add_vol("IN-C", "C1")
        add_vol("IN-C", "C2")
        add_vol("OUT-RACE", "D1")
        add_vol("OUT-RACE", "D2")

        cli_json(root, "handover", "package-add-inner", "--outer", "OUT-A",
                  "--inner", "IN-A", "--custodian", STUDIO)
        cli_json(root, "handover", "package-add-inner", "--outer", "OUT-B",
                  "--inner", "IN-B", "--custodian", STUDIO)

        for package, seal in [
            ("IN-A", "SEAL-IA"), ("IN-B", "SEAL-IB"), ("IN-C", "SEAL-IC"),
            ("OUT-A", "SEAL-OA"), ("OUT-B", "SEAL-OB"), ("OUT-RACE", "SEAL-RACE"),
        ]:
            cli_json(root, "handover", "seal", "--package", package, "--seal", seal,
                     "--operator", "studio-packer")

        # ---- 4. Ship WB-1 with per-volume released acceptance numbers -----
        ship_wb1 = {
            "operation_id": WB1,
            "sender": STUDIO,
            "carrier": CARRIER,
            "receiver": LIBRARY,
            "packages": ["OUT-A", "OUT-B", "IN-C"],
            "volume_acceptances": {
                "A1": acc["R-HO-A"], "A2": acc["R-HO-A"], "A3": acc["R-HO-A"],
                "B1": acc["R-HO-B"], "B2": acc["R-HO-B"], "B3": acc["R-HO-B"],
                "C1": acc["R-HO-C"], "C2": acc["R-HO-C"],
            },
            "operator": "studio-shipping-clerk",
        }
        ship_file = write_json(inbox / "ship-wb1.json", ship_wb1)
        ship_out = cli_json(root, "handover", "ship", "--payload-file", str(ship_file))["shipment"]
        check("shipment_snapshot_recorded",
              ship_out["waybill_id"] == WB1
              and ship_out["barcodes"] == ["A1", "A2", "A3", "B1", "B2", "B3", "C1", "C2"]
              and ship_out["seal_count"] == 5
              and ship_out["package_node_count"] == 5,
              json.dumps({k: ship_out.get(k) for k in ("barcodes", "seal_count", "package_node_count")},
                         ensure_ascii=False))
        wb1_view = cli_json(root, "handover", "waybill-show", "--waybill", WB1)["waybill"]
        check("waybill_manifest_has_acceptances",
              all(row["acceptance_id"].startswith("ACC-QC-HO-") for row in wb1_view["manifest"])
              and {s["seal_no"] for s in wb1_view["seals"]}
              == {"SEAL-IA", "SEAL-IB", "SEAL-IC", "SEAL-OA", "SEAL-OB"})
        check("custody_moved_to_carrier",
              all(cli_json(root, "handover", "volume-show", "--barcode", bc)["volume"]["custodian"] == CARRIER
                  for bc in ship_wb1["volume_acceptances"]))

        # ---- 5. Carrier suspends B3 in transit (moisture) ----------------
        susp = cli_json(root, "handover", "suspend", "--barcode", "B3",
                        "--actor", CARRIER, "--reason", "运输途中发现受潮迹象")
        check("carrier_suspends_in_transit", susp["changed"] is True
              and cli_json(root, "handover", "volume-show", "--barcode", "B3")["volume"]["suspended"])

        # ---- 6. Receipt scans that must be explicitly rejected -----------
        bad_wb = write_json(inbox / "rc-bad-wb.json", {
            "operation_id": "RC-NEG-WB", "waybill_id": "WB-DOES-NOT-EXIST",
            "operator": LIBRARY, "scans": [{"type": "package", "seal_no": "SEAL-OA"}]})
        err = cli_reject(root, "handover", "receive", "--payload-file", str(bad_wb))
        check("wrong_waybill_rejected",
              any(r["code"] == "wrong_waybill" for r in err["error"].get("reasons", [])),
              json.dumps(err, ensure_ascii=False)[:400])

        bad_seal = write_json(inbox / "rc-bad-seal.json", {
            "operation_id": "RC-NEG-SEAL", "waybill_id": WB1,
            "operator": LIBRARY, "scans": [{"type": "package", "seal_no": "SEAL-FAKE"}]})
        err = cli_reject(root, "handover", "receive", "--payload-file", str(bad_seal))
        check("wrong_seal_rejected",
              any(r["code"] == "wrong_seal" for r in err["error"].get("reasons", [])),
              json.dumps(err, ensure_ascii=False)[:400])

        inside_vol = write_json(inbox / "rc-inside-vol.json", {
            "operation_id": "RC-NEG-VOL", "waybill_id": WB1,
            "operator": LIBRARY, "scans": [{"type": "volume", "barcode": "A1"}]})
        err = cli_reject(root, "handover", "receive", "--payload-file", str(inside_vol))
        codes = [r["code"] for r in err["error"].get("reasons", [])]
        check("inside_sealed_volume_rejected", "not_exposed" in codes
              and err["error"]["reasons"][0].get("blocked_by_seal") == "SEAL-IA",
              json.dumps(codes))

        inside_inner = write_json(inbox / "rc-inside-inner.json", {
            "operation_id": "RC-NEG-INNER", "waybill_id": WB1,
            "operator": LIBRARY, "scans": [{"type": "package", "seal_no": "SEAL-IA"}]})
        err = cli_reject(root, "handover", "receive", "--payload-file", str(inside_inner))
        check("inner_inside_sealed_outer_rejected",
              any(r["code"] == "not_exposed" and r.get("blocked_by_seal") == "SEAL-OA"
                  for r in err["error"].get("reasons", [])),
              json.dumps(err["error"].get("reasons", []), ensure_ascii=False)[:400])

        # ---- 7. Register the OUT-B seal break; custody must not change -----
        brk = cli_json(root, "handover", "break", "--waybill", WB1,
                       "--seal", "SEAL-OB", "--operator", "LIB-clerk", "--reason", "到馆拆外箱")
        check("outer_break_custody_unchanged", brk["break"]["custody_changed"] is False
              and cli_json(root, "handover", "volume-show", "--barcode", "B3")["volume"]["custodian"] == CARRIER
              and cli_json(root, "handover", "volume-show", "--barcode", "B1")["volume"]["custodian"] == CARRIER)

        # B1 is still inside the intact sealed IN-B -> single scan rejected.
        b1_blocked = write_json(inbox / "rc-b1-blocked.json", {
            "operation_id": "RC-NEG-B1", "waybill_id": WB1,
            "operator": LIBRARY, "scans": [{"type": "volume", "barcode": "B1"}]})
        err = cli_reject(root, "handover", "receive", "--payload-file", str(b1_blocked))
        check("sealed_inner_blocks_single_book",
              any(r["code"] == "not_exposed" and r.get("blocked_by_seal") == "SEAL-IB"
                  for r in err["error"].get("reasons", [])))

        # ---- 8. Whole intact OUT-A receipt (no break needed for a root) ---
        rc01 = write_json(inbox / "rc-01-out-a.json", {
            "operation_id": "RC-01", "waybill_id": WB1, "operator": "LIB-clerk",
            "scans": [{"type": "package", "seal_no": "SEAL-OA"}]})
        rc01_out = cli_json(root, "handover", "receive", "--payload-file", str(rc01))["receipt"]
        check("whole_outer_received",
              rc01_out["received_barcodes"] == ["A1", "A2", "A3"]
              and rc01_out["waybill_status"] == "partially_received"
              and set(rc01_out["outstanding_barcodes"]) == {"B1", "B2", "B3", "C1", "C2"})

        # Idempotent replay of RC-01; changed content under the same op rejected.
        replay = cli_json(root, "handover", "receive", "--payload-file", str(rc01))["receipt"]
        rc01_changed = write_json(inbox / "rc-01-changed.json", {
            "operation_id": "RC-01", "waybill_id": WB1, "operator": "LIB-clerk",
            "scans": [{"type": "package", "seal_no": "SEAL-OB"}]})
        conflict = cli_reject(root, "handover", "receive", "--payload-file", str(rc01_changed))
        check("idempotent_replay_and_conflict",
              replay["idempotent_replay"] is True and replay["received_barcodes"] == ["A1", "A2", "A3"]
              and conflict["error"]["type"] == "HandoverConflictError",
              conflict["error"]["type"])

        # Duplicate whole OUT-A with a new operation is rejected.
        dup = write_json(inbox / "rc-dup-oa.json", {
            "operation_id": "RC-DUP-OA", "waybill_id": WB1, "operator": "LIB-clerk",
            "scans": [{"type": "package", "seal_no": "SEAL-OA"}]})
        err = cli_reject(root, "handover", "receive", "--payload-file", str(dup))
        check("duplicate_whole_receipt_rejected",
              any(r["code"] == "duplicate_receipt" for r in err["error"].get("reasons", [])))

        # ---- 9. Receive the exposed intact inner IN-B whole --------------
        rc02 = write_json(inbox / "rc-02-in-b.json", {
            "operation_id": "RC-02", "waybill_id": WB1, "operator": "LIB-clerk",
            "scans": [{"type": "package", "seal_no": "SEAL-IB"}]})
        rc02_out = cli_json(root, "handover", "receive", "--payload-file", str(rc02))["receipt"]
        check("whole_inner_received",
              rc02_out["received_barcodes"] == ["B1", "B2"]
              and cli_json(root, "handover", "volume-show", "--barcode", "B1")["volume"]["custodian"] == LIBRARY
              and cli_json(root, "handover", "package-show", "--package", "IN-B")["tree"]["custodian"] == LIBRARY)

        # ---- 10. Receive the suspended loose B3 individually --------------
        rc03 = write_json(inbox / "rc-03-b3.json", {
            "operation_id": "RC-03", "waybill_id": WB1, "operator": "LIB-clerk",
            "scans": [{"type": "volume", "barcode": "B3"}]})
        rc03_out = cli_json(root, "handover", "receive", "--payload-file", str(rc03))["receipt"]
        b3_view = cli_json(root, "handover", "volume-show", "--barcode", "B3")["volume"]
        check("suspended_volume_received_preserved",
              rc03_out["received_barcodes"] == ["B3"] and b3_view["custodian"] == LIBRARY
              and b3_view["suspended"] is True
              and b3_view["suspension_reason"] == "运输途中发现受潮迹象",
              json.dumps(b3_view, ensure_ascii=False))

        # Library clears the hold (it is now the custodian) and repacks B3.
        cli_json(root, "handover", "resume", "--barcode", "B3", "--actor", LIBRARY,
                 "--reason", "馆内复查合格，解除暂停")
        cli_json(root, "handover", "package-create", "--package", "IN-NEW",
                 "--kind", "inner", "--custodian", LIBRARY)
        cli_json(root, "handover", "package-add-volume", "--package", "IN-NEW",
                 "--barcode", "B3", "--custodian", LIBRARY)
        cli_json(root, "handover", "seal", "--package", "IN-NEW", "--seal", "SEAL-NEW-1",
                 "--operator", "LIB-packer")
        ship_wb2 = {
            "operation_id": WB2,
            "sender": LIBRARY,
            "carrier": CARRIER2,
            "receiver": LIBRARY2,
            "packages": ["IN-NEW"],
            "volume_acceptances": {"B3": acc["R-HO-B"]},
            "operator": "library-resend-clerk",
        }
        ship_wb2_file = write_json(inbox / "ship-wb2.json", ship_wb2)
        wb2_out = cli_json(root, "handover", "ship", "--payload-file", str(ship_wb2_file))["shipment"]

        wb1_mid = cli_json(root, "handover", "waybill-show", "--waybill", WB1)["waybill"]
        check("repack_reship_while_outstanding",
              wb2_out["waybill_id"] == WB2 and wb2_out["barcodes"] == ["B3"]
              and wb1_mid["status"] == "partially_received"
              and wb1_mid["outstanding_barcodes"] == ["C1", "C2"]
              and len(wb1_mid["delivered_barcodes"]) == 6,
              json.dumps(wb1_mid["outstanding_barcodes"]))

        # ---- 11. Old waybill history stays as of the shipment facts ------
        wb2_view = cli_json(root, "handover", "waybill-show", "--waybill", WB2)["waybill"]
        check("old_waybill_history_unchanged",
              [row["barcode"] for row in wb1_mid["manifest"]]
              == ["A1", "A2", "A3", "B1", "B2", "B3", "C1", "C2"]
              and all(row["acceptance_id"] == ship_wb1["volume_acceptances"][row["barcode"]]
                      for row in wb1_mid["manifest"])
              and {s["seal_no"] for s in wb1_mid["seals"]}
              == {"SEAL-OA", "SEAL-IA", "SEAL-OB", "SEAL-IB", "SEAL-IC"}
              and [r["receipt_op_id"] for r in wb1_mid["receipts"]] == ["RC-01", "RC-02", "RC-03"]
              and [s["seal_no"] for s in wb2_view["seals"]] == ["SEAL-NEW-1"]
              and wb2_view["manifest"][0]["acceptance_id"] == acc["R-HO-B"])

        # ---- 12. Restart via the standard recover entry point -------------
        rec = cli_json(root, "recover")
        check("restart_recover_reports_handover",
              "handover_recovery" in rec and rec["handover_recovery"]["waybills"] == 2,
              json.dumps(rec.get("handover_recovery", {}), ensure_ascii=False)[:300])
        wb1_after = cli_json(root, "handover", "waybill-show", "--waybill", WB1)["waybill"]
        b3_after = cli_json(root, "handover", "volume-show", "--barcode", "B3")["volume"]
        check("restart_view_ok",
              wb1_after["status"] == "partially_received"
              and wb1_after["outstanding_barcodes"] == ["C1", "C2"]
              and b3_after["custodian"] == CARRIER2
              and b3_after["open_waybill_id"] == WB2
              and cli_json(root, "handover", "waybill-show", "--waybill", WB2)["waybill"]["status"] == "in_transit")

        # ---- 13. Later receipt of the last two books closes WB-1 ---------
        rc04 = write_json(inbox / "rc-04-in-c.json", {
            "operation_id": "RC-04", "waybill_id": WB1, "operator": "LIB-clerk",
            "scans": [{"type": "package", "seal_no": "SEAL-IC"}]})
        rc04_out = cli_json(root, "handover", "receive", "--payload-file", str(rc04))["receipt"]
        wb1_done = cli_json(root, "handover", "waybill-show", "--waybill", WB1)["waybill"]
        check("later_receipt_completes_waybill",
              rc04_out["received_barcodes"] == ["C1", "C2"]
              and rc04_out["waybill_status"] == "completed"
              and wb1_done["outstanding_barcodes"] == []
              and len(wb1_done["delivered_barcodes"]) == 8)

        # ---- 13b. Handover never changes the original photo QC conclusion --
        qc_acc = cli_json(root, "qc", "acceptance", "--acceptance-id", acc["R-HO-B"])
        qc_verify = cli_json(root, "qc", "verify-acceptance",
                             "--acceptance-id", acc["R-HO-B"])
        check("qc_acceptance_conclusion_unchanged",
              qc_acc["status"] == "issued" and qc_acc["repair_id"] == "R-HO-B"
              and qc_verify.get("ok") is True
              and qc_verify.get("evidence_entries", 0) >= 4,
              json.dumps({"status": qc_acc.get("status"), "verify": qc_verify}, ensure_ascii=False)[:300])

        # ---- 14. Real-process race: two shipments, same volume set --------
        race_a = write_json(inbox / "ship-race-a.json", {
            "operation_id": "WB-RACE-A", "sender": STUDIO, "carrier": CARRIER,
            "receiver": LIBRARY, "packages": ["OUT-RACE"],
            "volume_acceptances": {"D1": acc["R-HO-D"], "D2": acc["R-HO-D"]},
            "operator": "race-a",
        })
        race_b = write_json(inbox / "ship-race-b.json", {
            "operation_id": "WB-RACE-B", "sender": STUDIO, "carrier": CARRIER,
            "receiver": LIBRARY, "packages": ["OUT-RACE"],
            "volume_acceptances": {"D1": acc["R-HO-D"], "D2": acc["R-HO-D"]},
            "operator": "race-b",
        })
        pa = run_cli_popen(root, "handover", "ship", "--payload-file", str(race_a))
        pb = run_cli_popen(root, "handover", "ship", "--payload-file", str(race_b))
        out_a, err_a = pa.communicate(timeout=180)
        out_b, err_b = pb.communicate(timeout=180)
        winners = []
        rejects = []
        for name, proc_rc, out, err in (("A", pa.returncode, out_a, err_a),
                                        ("B", pb.returncode, out_b, err_b)):
            if proc_rc == 0:
                winners.append(name)
            else:
                try:
                    payload = json.loads(err)
                    rejects.append(payload["error"].get("type", "?"))
                except json.JSONDecodeError:
                    rejects.append(f"non-json:{err[-200:]}")
        d1 = cli_json(root, "handover", "volume-show", "--barcode", "D1")["volume"]
        winner_wb = d1["open_waybill_id"]
        loser_wb = "WB-RACE-B" if winner_wb == "WB-RACE-A" else "WB-RACE-A"
        loser_proc = run_cli(root, "handover", "waybill-show", "--waybill", loser_wb)
        check("concurrent_race_one_winner",
              len(winners) == 1 and len(rejects) == 1 and winner_wb in ("WB-RACE-A", "WB-RACE-B")
              and loser_proc.returncode == 2 and d1["custodian"] == CARRIER,
              f"winners={winners} rejects={rejects} d1={d1}")

        overview = cli_json(root, "handover", "overview")["overview"]
        check("overview_counts", overview["volumes"] == 10 and overview["waybills"] == 3
              and set(overview["open_waybills"]) == {WB2, winner_wb},
              json.dumps(overview, ensure_ascii=False))

    except AssertionError as exc:
        report = {
            "ok": False,
            "error": str(exc),
            "assertions": assertions,
            "root": str(root),
        }
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
        print(f"[handover] WORKFLOW FAILED: {exc}", file=sys.stderr)
        return 1

    report = {
        "ok": True,
        "root": str(root),
        "assertions": assertions,
        "acceptance_ids": acc,
        "waybills": [WB1, WB2, winner_wb],
        "overview": overview,
    }
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    print(f"[handover] all {len(assertions)} checks passed; report root={root}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
