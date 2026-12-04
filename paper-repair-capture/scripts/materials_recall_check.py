#!/usr/bin/env python3
"""End-to-end material recall workflow driven by real CLI processes.

This is the re-runnable local entry for the 修复浆糊 (repair-paste) recall
layer on top of the existing capture station / QC / handover services:

  * 工作室 STUDIO registers two raw batches, partially draws them into two
    mixed batches and records actual treatment usage on several books;
  * the responsible manager opens two recalls (one on a raw batch, one on a
    mix descendant), and ``materials recall-show`` lists every current hit
    with treatment id, version, at least one batch path, current custodian,
    in-transit waybill and per-hit disposition status;
  * usage remains recordable/correctable after the recall; a correction that
    removes the recalled material drops the hit and one that re-introduces it
    creates a new, unconfirmed version;
  * the studio/library custodians confirm disposition with the complete hit
    set; incomplete, stale or empty hit lists are rejected and keep their
    decision record; confirming one recall leaves an independent recall
    pending, and the original ``handover ship`` entry gate rejects a new
    waybill naming both the barcode and the blocking recall id;
  * after every recall is confirmed the books ship under the unchanged
    handover workflow; a later recall correction makes the in-transit hit
    pending again (carrier delivery/receipt still works);
  * ``cli recover`` plus fresh CLI queries prove restart durability, and
    replaying a material operation number returns the original receipt while
    reusing it for different content is rejected.

The script bootstraps the original photo/QC service in-process only to
produce released acceptance sheets (ACC-...); every material business
operation runs as a separate ``python -m capture_station.cli`` process against
the same directories.  Progress goes to stderr; the final JSON report goes to
stdout.  Exit code 0 means every assertion held.

Usage:
    python3 scripts/materials_recall_check.py [--root runtime/materials-recall]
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
REPAIR = "R-MAT-ONE"


def env() -> dict[str, str]:
    result = dict(os.environ)
    result["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + result["PYTHONPATH"] if result.get("PYTHONPATH") else ""
    )
    return result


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
        cmd, cwd=ROOT, env=env(), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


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


def cli_json(root: Path, *args: str) -> dict:
    proc = run_cli(root, *args)
    if proc.returncode != 0:
        raise AssertionError(
            f"CLI {' '.join(args[:5])} failed rc={proc.returncode}\n"
            f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-2000:]}"
        )
    return json.loads(proc.stdout)


def cli_reject(root: Path, *args: str) -> dict:
    """Run a CLI command expected to fail with the structured material error."""
    proc = run_cli(root, *args)
    if proc.returncode == 0:
        raise AssertionError(
            f"expected rejection but CLI succeeded: {' '.join(args[:5])}\n{proc.stdout[-1000:]}"
        )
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


def bootstrap_acceptance(root: Path) -> str:
    """Drive the original capture/QC service to a formally released sheet."""
    station = CaptureStation(root / "photo-archive", root / "ticket-files")
    photos = [
        PhotoInput(
            page=page,
            sequence=seq,
            data=test_bytes(f"materials-wf:{REPAIR}:{page}:{seq}", SIZE),
        )
        for page, seq in COORDS
    ]
    station.submit_repair(
        SubmitRequest(operation_id="op-sub-QC-MAT", repair_id=REPAIR, photos=tuple(photos))
    )
    station.create_qc_order(REPAIR, 1, ["qc-alice", "qc-bob"], SLOTS, order_id="QC-MAT")
    passes = [{"slot_no": i, "verdict": "pass"} for i in range(1, 5)]
    station.submit_qc_batch("QC-MAT", "qc-alice", 1, passes, batch_id="B-QC-MAT-A")
    station.submit_qc_batch("QC-MAT", "qc-bob", 1, passes, batch_id="B-QC-MAT-B")
    return str(station.release_qc_order("QC-MAT")["acceptance_id"])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    args = parser.parse_args()
    root = (
        Path(args.root)
        if args.root
        else Path(tempfile.mkdtemp(prefix="materials-recall-"))
    )
    root.mkdir(parents=True, exist_ok=True)
    inbox = root / "inputs"
    inbox.mkdir(exist_ok=True)

    assertions: dict[str, bool] = {}

    def check(name: str, condition: bool, detail: str = "") -> None:
        assertions[name] = bool(condition)
        print(
            f"[materials] {'PASS' if condition else 'FAIL'}: {name} {detail}",
            file=sys.stderr,
        )
        if not condition:
            raise AssertionError(f"assertion failed: {name} {detail}")

    try:
        # ---- 0. Original QC service produces the released acceptance ------
        acceptance = bootstrap_acceptance(root)
        check("acceptance_bootstrapped", acceptance == "ACC-QC-MAT", acceptance)

        # ---- 1. Local roles and physical volumes -------------------------
        cli_json(root, "handover", "party-register", "--party", STUDIO, "--role", "studio",
                 "--name", "纸本修复工作室")
        cli_json(root, "handover", "party-register", "--party", CARRIER, "--role", "carrier",
                 "--name", "承运物流·甲")
        cli_json(root, "handover", "party-register", "--party", LIBRARY, "--role", "library",
                 "--name", "省图书馆接收馆")
        for barcode in ("BK-1", "BK-2", "BK-3", "BK-4", "BK-5"):
            cli_json(root, "handover", "volume-register", "--barcode", barcode,
                     "--repair", REPAIR, "--custodian", STUDIO)

        # ---- 2. Raw batches, partial draws and transitive mixes ----------
        raw_a = cli_json(root, "materials", "batch-register", "--batch", "RAW-2026-A",
                         "--weight-mg", "1000", "--material", "小麦淀粉浆糊",
                         "--operator", "studio-storekeeper", "--op", "MAT-OP-RAW-A")
        check("raw_batches_registered", raw_a["batch"]["balance_mg"] == 1000)
        cli_json(root, "materials", "batch-register", "--batch", "RAW-2026-B",
                 "--weight-mg", "600", "--material", "明胶浆糊",
                 "--operator", "studio-storekeeper")

        mix1_file = write_json(inbox / "mix-1.json", {"RAW-2026-A": 350, "RAW-2026-B": 150})
        mix1 = cli_json(root, "materials", "mix", "--output", "MIX-2026-01",
                        "--inputs-file", str(mix1_file), "--note", "一号混配缸",
                        "--op", "MAT-OP-MIX-1")["batch"]
        check("mix_conserves_weight",
              mix1["balance_mg"] == 500
              and mix1["sources"] == ["MIX-2026-01", "RAW-2026-A", "RAW-2026-B"],
              json.dumps(mix1, ensure_ascii=False))

        mix2_file = write_json(inbox / "mix-2.json", {"MIX-2026-01": 200})
        mix2 = cli_json(root, "materials", "mix", "--output", "MIX-2026-02",
                        "--inputs-file", str(mix2_file), "--op", "MAT-OP-MIX-2")["batch"]
        check("nested_mix_sources_transitive",
              mix2["balance_mg"] == 200
              and "RAW-2026-A" in mix2["sources"]
              and "MIX-2026-01" in mix2["sources"],
              json.dumps(mix2["sources"], ensure_ascii=False))

        balance_a = cli_json(root, "materials", "balance", "--batch", "RAW-2026-A")["batch"]
        balance_b = cli_json(root, "materials", "balance", "--batch", "RAW-2026-B")["batch"]
        check("partial_draws_leave_remainder",
              balance_a["balance_mg"] == 650 and balance_b["balance_mg"] == 450,
              f"A={balance_a['balance_mg']} B={balance_b['balance_mg']}")

        # Rejected mix: overdraw + unknown batch must both be reported and
        # nothing may be debited.
        bad_mix_file = write_json(inbox / "mix-bad.json", {"RAW-2026-B": 999, "RAW-NOPE": 10})
        err = cli_reject(root, "materials", "mix", "--output", "MIX-BAD",
                         "--inputs-file", str(bad_mix_file))
        codes = sorted({r["code"] for r in err["error"].get("reasons", [])})
        still_b = cli_json(root, "materials", "balance", "--batch", "RAW-2026-B")["batch"]
        check("bad_mix_rejected_whole",
              codes == ["insufficient_balance", "unknown_batch"]
              and still_b["balance_mg"] == 450
              and "MIX-BAD" not in {b["batch_id"] for b in
                                    cli_json(root, "materials", "batches")["batches"]},
              json.dumps(codes))

        # ---- 3. Actual treatment usage on registered barcodes ------------
        usage_bk1 = write_json(inbox / "usage-bk1.json", {"MIX-2026-02": 40})
        t1 = cli_json(root, "materials", "record-usage", "--barcode", "BK-1",
                      "--treatment", "TRT-BK-1", "--usage-file", str(usage_bk1),
                      "--repair", REPAIR, "--operator", "restorer-li",
                      "--op", "MAT-OP-USE-1")["treatment"]
        usage_bk2 = write_json(inbox / "usage-bk2.json", {"MIX-2026-01": 25})
        cli_json(root, "materials", "record-usage", "--barcode", "BK-2",
                 "--treatment", "TRT-BK-2", "--usage-file", str(usage_bk2),
                 "--repair", REPAIR, "--operator", "restorer-li")
        usage_bk3 = write_json(inbox / "usage-bk3.json", {"RAW-2026-B": 30})
        cli_json(root, "materials", "record-usage", "--barcode", "BK-3",
                 "--treatment", "TRT-BK-3", "--usage-file", str(usage_bk3),
                 "--repair", REPAIR, "--operator", "restorer-li")
        check("treatment_usage_recorded",
              t1["current_version"] == 1
              and t1["current_usage"] == [{"batch_id": "MIX-2026-02", "amount_mg": 40}]
              and cli_json(root, "materials", "balance", "--batch", "MIX-2026-02")["batch"]["balance_mg"] == 160,
              json.dumps(t1["current_usage"], ensure_ascii=False))

        # ---- 4. Two recalls: raw ancestor and one of its mixes -----------
        recall_a = cli_json(root, "materials", "recall-open", "--batch", "RAW-2026-A",
                            "--recall", "RCL-RAW-A", "--reason", "原料批受潮",
                            "--manager", "STUDIO-manager", "--op", "MAT-OP-RCL-A")["recall"]
        recall_m = cli_json(root, "materials", "recall-open", "--batch", "MIX-2026-01",
                            "--recall", "RCL-MIX-1", "--reason", "混配复查不合格",
                            "--manager", "STUDIO-manager")["recall"]
        check("recalls_opened", recall_a["status"] == "open" and recall_m["status"] == "open")

        impact_a = cli_json(root, "materials", "recall-show", "--recall", "RCL-RAW-A")["impact"]
        check("recall_lists_current_hits_with_paths",
              impact_a["affected_count"] == 2
              and impact_a["pending_barcodes"] == ["BK-1", "BK-2"]
              and impact_a["volumes"][0]["custodian"] == STUDIO
              and impact_a["volumes"][0]["contact"]["name"] == "纸本修复工作室"
              and impact_a["volumes"][0]["treatments"][0]["treatment_id"] == "TRT-BK-1"
              and impact_a["volumes"][0]["treatments"][0]["version"] == 1
              and impact_a["volumes"][0]["treatments"][0]["paths"]
              == [["RAW-2026-A", "MIX-2026-01", "MIX-2026-02"]]
              and impact_a["volumes"][1]["treatments"][0]["paths"]
              == [["RAW-2026-A", "MIX-2026-01"]],
              json.dumps(impact_a["volumes"], ensure_ascii=False)[:900])

        # ---- 5. Usage after the recall is accepted and judged live -------
        corrected = write_json(inbox / "usage-bk1-correct.json", {"MIX-2026-01": 15})
        corr = cli_json(root, "materials", "correct-usage", "--treatment", "TRT-BK-1",
                        "--expected-version", "1", "--usage-file", str(corrected),
                        "--op", "MAT-OP-CORR-1")
        check("correction_keeps_history_and_rebills",
              corr["treatment"]["current_version"] == 2
              and len(corr["treatment"]["versions"]) == 2
              and corr["reversed_usage"] == [{"batch_id": "MIX-2026-02", "amount_mg": 40}]
              and cli_json(root, "materials", "balance", "--batch", "MIX-2026-02")["batch"]["balance_mg"] == 200,
              json.dumps(corr["reversed_usage"], ensure_ascii=False))
        impact_a2 = cli_json(root, "materials", "recall-show", "--recall", "RCL-RAW-A")["impact"]
        check("recall_follows_corrected_facts",
              impact_a2["volumes"][0]["treatments"][0]["version"] == 2
              and impact_a2["volumes"][0]["status"] == "pending"
              and impact_a2["pending_count"] == 2,
              json.dumps(impact_a2["volumes"][0]["treatments"][0], ensure_ascii=False))

        stale_err = cli_reject(root, "materials", "correct-usage", "--treatment", "TRT-BK-1",
                               "--expected-version", "1",
                               "--usage-json", '{"MIX-2026-01": 5}')
        check("stale_correction_rejected",
              stale_err["error"]["type"] == "MaterialsConflictError",
              stale_err["error"]["type"])

        # correction that removes the recalled material entirely -> no hit
        clean = write_json(inbox / "usage-bk2-clean.json", {"RAW-2026-B": 20})
        cli_json(root, "materials", "correct-usage", "--treatment", "TRT-BK-2",
                 "--expected-version", "1", "--usage-file", str(clean))
        impact_m = cli_json(root, "materials", "recall-show", "--recall", "RCL-MIX-1")["impact"]
        check("correction_removes_one_recall_hit",
              impact_m["affected_count"] == 1
              and impact_m["pending_barcodes"] == ["BK-1"]
              and "BK-2" not in {v["barcode"] for v in impact_m["volumes"]},
              json.dumps(impact_m["pending_barcodes"], ensure_ascii=False))

        # and a later correction that re-introduces it brings the hit back
        reinstate = write_json(inbox / "usage-bk2-back.json", {"MIX-2026-01": 10, "RAW-2026-B": 5})
        cli_json(root, "materials", "correct-usage", "--treatment", "TRT-BK-2",
                 "--expected-version", "2", "--usage-file", str(reinstate))
        impact_m = cli_json(root, "materials", "recall-show", "--recall", "RCL-MIX-1")["impact"]
        bk2 = [v for v in impact_m["volumes"] if v["barcode"] == "BK-2"][0]
        check("recall_reopens_on_new_version",
              "BK-2" in impact_m["pending_barcodes"]
              and bk2["hit_versions"] == [3]
              and bk2["current_hits"] == [{"treatment_id": "TRT-BK-2", "version": 3}],
              json.dumps(bk2, ensure_ascii=False)[:500])

        # ---- 6. Disposition confirmations: completeness and independence --
        # Give BK-2 a second current treatment hit so both recalls see two
        # hit versions for it; a partial list must then be rejected.
        second = write_json(inbox / "usage-bk2-second.json", {"MIX-2026-01": 5})
        cli_json(root, "materials", "record-usage", "--barcode", "BK-2",
                 "--treatment", "TRT-BK-2B", "--usage-file", str(second))
        bk2_hits = {v["barcode"]: v for v in
                    cli_json(root, "materials", "recall-show", "--recall", "RCL-RAW-A")["impact"]["volumes"]}
        check("two_current_hits_for_bk2",
              sorted(p["treatment_id"] for p in bk2_hits["BK-2"]["current_hits"])
              == ["TRT-BK-2", "TRT-BK-2B"],
              json.dumps(bk2_hits["BK-2"]["current_hits"], ensure_ascii=False))

        err = cli_reject(root, "materials", "confirm-disposition", "--recall", "RCL-RAW-A",
                         "--barcode", "BK-2", "--hit", "TRT-BK-2@3",
                         "--party", STUDIO, "--op", "MAT-OP-CONF-MISSING")
        check("incomplete_confirmation_rejected",
              err["error"]["type"] == "MaterialsRejectionError"
              and {r["code"] for r in err["error"].get("reasons", [])} == {"missing_hit"},
              json.dumps(err["error"].get("reasons", []), ensure_ascii=False)[:300])

        # BK-2 hits both recalls with the same two current pairs; confirming
        # one recall leaves the other independently pending.
        conf_a = cli_json(root, "materials", "confirm-disposition",
                          "--recall", "RCL-MIX-1", "--barcode", "BK-2",
                          "--hit", "TRT-BK-2@3", "--hit", "TRT-BK-2B@1",
                          "--party", STUDIO,
                          "--op", "MAT-OP-CONF-1")["recall_id"]
        mix_after = cli_json(root, "materials", "recall-show", "--recall", "RCL-MIX-1")["impact"]
        mix_bk2 = [v for v in mix_after["volumes"] if v["barcode"] == "BK-2"][0]
        check("one_recall_confirmed",
              conf_a == "RCL-MIX-1"
              and mix_bk2["status"] == "confirmed"
              and mix_after["pending_barcodes"] == ["BK-1"],
              json.dumps(mix_after["pending_barcodes"], ensure_ascii=False))

        # RCL-RAW-A still pending for BK-2 because that recall is independent.
        raw_after = cli_json(root, "materials", "recall-show", "--recall", "RCL-RAW-A")["impact"]
        check("independent_recall_stays_pending",
              "BK-2" in raw_after["pending_barcodes"]
              and cli_json(root, "materials", "volume-show", "--barcode", "BK-2")["volume"]["has_pending_recall"] is True,
              json.dumps(raw_after["pending_barcodes"]))

        # BK-1 hits both recalls through its current TRT-BK-1 v2; confirm
        # RCL-RAW-A for BK-1, then probe a stale/missing correction version.
        cli_json(root, "materials", "confirm-disposition", "--recall", "RCL-RAW-A",
                 "--barcode", "BK-1", "--hit", "TRT-BK-1@2", "--party", STUDIO)
        cli_json(root, "materials", "confirm-disposition", "--recall", "RCL-MIX-1",
                 "--barcode", "BK-1", "--hit", "TRT-BK-1@2", "--party", STUDIO)
        # probing a non-current hit must reject and leave no valid record
        stale_conf = cli_reject(root, "materials", "confirm-disposition",
                                "--recall", "RCL-RAW-A", "--barcode", "BK-2",
                                "--hit", "TRT-BK-2@2", "--party", STUDIO,
                                "--op", "MAT-OP-CONF-STALE")
        check("stale_hit_confirmation_rejected",
              {r["code"] for r in stale_conf["error"].get("reasons", [])} == {"missing_hit", "stale_hit"},
              json.dumps(stale_conf["error"].get("reasons", []), ensure_ascii=False)[:300])

        no_hit = cli_reject(root, "materials", "confirm-disposition",
                            "--recall", "RCL-RAW-A", "--barcode", "BK-5",
                            "--hit", "TRT-BK-1@2", "--party", STUDIO)
        check("no_current_hit_confirmation_rejected",
              {r["code"] for r in no_hit["error"].get("reasons", [])} == {"no_current_hit"})

        # ---- 7. Shipment gate: block until every recall is confirmed -----
        cli_json(root, "handover", "package-create", "--package", "OUT-MAT",
                 "--kind", "outer", "--custodian", STUDIO)
        for barcode in ("BK-1", "BK-2"):
            cli_json(root, "handover", "package-add-volume", "--package", "OUT-MAT",
                     "--barcode", barcode, "--custodian", STUDIO)
        cli_json(root, "handover", "seal", "--package", "OUT-MAT", "--seal", "SEAL-MAT-1",
                 "--operator", "studio-packer")

        blocked_ship = write_json(inbox / "ship-blocked.json", {
            "operation_id": "WB-MAT-BLOCKED", "sender": STUDIO, "carrier": CARRIER,
            "receiver": LIBRARY, "packages": ["OUT-MAT"],
            "volume_acceptances": {"BK-1": acceptance, "BK-2": acceptance},
            "operator": "studio-clerk",
        })
        err = cli_reject(root, "handover", "ship", "--payload-file", str(blocked_ship))
        reasons = [r for r in err["error"].get("reasons", []) if r.get("code") == "recall_pending"]
        check("ship_gate_blocks_pending_recall",
              err["error"]["type"] == "HandoverRejectionError"
              and {r["recall_id"] for r in reasons} == {"RCL-RAW-A"}
              and {r["barcode"] for r in reasons} == {"BK-2"},
              json.dumps(reasons, ensure_ascii=False)[:500])
        check("ship_gate_changed_no_custody",
              cli_json(root, "handover", "volume-show", "--barcode", "BK-2")["volume"]["custodian"] == STUDIO
              and not cli_json(root, "handover", "waybills")["waybills"])

        # Confirming BK-2 for RCL-RAW-A clears the last gate.
        cli_json(root, "materials", "confirm-disposition", "--recall", "RCL-RAW-A",
                 "--barcode", "BK-2", "--hit", "TRT-BK-2@3",
                 "--hit", "TRT-BK-2B@1", "--party", STUDIO)
        ship_ok = write_json(inbox / "ship-ok.json", {
            "operation_id": "WB-MAT-1", "sender": STUDIO, "carrier": CARRIER,
            "receiver": LIBRARY, "packages": ["OUT-MAT"],
            "volume_acceptances": {"BK-1": acceptance, "BK-2": acceptance},
            "operator": "studio-clerk",
        })
        shipped = cli_json(root, "handover", "ship", "--payload-file", str(ship_ok))["shipment"]
        check("ship_gate_opens_after_confirmation",
              shipped["status"] == "in_transit"
              and cli_json(root, "handover", "volume-show", "--barcode", "BK-1")["volume"]["custodian"] == CARRIER,
              json.dumps(shipped.get("barcodes")))

        # ---- 8. A post-confirmation correction re-pends the hit ----------
        late = write_json(inbox / "usage-bk3-late.json", {"RAW-2026-A": 5, "RAW-2026-B": 10})
        cli_json(root, "materials", "correct-usage", "--treatment", "TRT-BK-3",
                 "--expected-version", "1", "--usage-file", str(late))
        late_impact = cli_json(root, "materials", "recall-show", "--recall", "RCL-RAW-A")["impact"]
        bk3 = [
            volume
            for volume in late_impact["volumes"]
            if volume["barcode"] == "BK-3"
        ]
        check("in_transit_hit_uses_current_custodian",
              bk3
              and bk3[0]["custodian"] == STUDIO
              and bk3[0]["status"] == "pending"
              and bk3[0]["treatments"][0]["version"] == 2,
              json.dumps(bk3, ensure_ascii=False)[:500])

        # A correction that re-introduces the recalled batch on a not-yet
        # shipped book blocks its shipment (BK-3), proving the gate judges the
        # corrected current facts and not the facts at recall time.
        cli_json(root, "handover", "package-create", "--package", "OUT-MAT-3",
                 "--kind", "outer", "--custodian", STUDIO)
        cli_json(root, "handover", "package-add-volume", "--package", "OUT-MAT-3",
                 "--barcode", "BK-3", "--custodian", STUDIO)
        cli_json(root, "handover", "seal", "--package", "OUT-MAT-3", "--seal", "SEAL-MAT-3",
                 "--operator", "studio-packer")
        blocked = cli_reject(root, "handover", "ship", "--payload-json", json.dumps({
            "operation_id": "WB-MAT-3", "sender": STUDIO, "carrier": CARRIER,
            "receiver": LIBRARY, "packages": ["OUT-MAT-3"],
            "volume_acceptances": {"BK-3": acceptance}, "operator": "studio-clerk",
        }))
        recall_ids = sorted({r["recall_id"] for r in blocked["error"].get("reasons", [])
                             if r.get("code") == "recall_pending"})
        check("late_correction_blocks_ship_again", recall_ids == ["RCL-RAW-A"],
              json.dumps(recall_ids))
        cli_json(root, "materials", "confirm-disposition", "--recall", "RCL-RAW-A",
                 "--barcode", "BK-3", "--hit", "TRT-BK-3@2", "--party", STUDIO)
        shipped3 = cli_json(root, "handover", "ship", "--payload-json", json.dumps({
            "operation_id": "WB-MAT-3", "sender": STUDIO, "carrier": CARRIER,
            "receiver": LIBRARY, "packages": ["OUT-MAT-3"],
            "volume_acceptances": {"BK-3": acceptance}, "operator": "studio-clerk",
        }))["shipment"]
        check("confirmed_again_after_correction", shipped3["status"] == "in_transit")

        # ---- 9. Shipments/receipts continue; hits follow the custodian --------
        transit = cli_json(root, "materials", "recall-show", "--recall", "RCL-RAW-A")["impact"]
        bk1 = [v for v in transit["volumes"] if v["barcode"] == "BK-1"][0]
        check("contact_follows_actual_custodian",
              bk1["custodian"] == CARRIER
              and bk1["contact"]["name"] == "承运物流·甲"
              and bk1["in_transit_waybill"]["waybill_id"] == "WB-MAT-1",
              json.dumps(bk1, ensure_ascii=False)[:400])

        # Carrier delivery and library receipt keep working under the
        # original workflow; the recall layer never rewrites the issued
        # waybill, acceptance sheet or shipment receipt.
        cli_json(root, "handover", "break", "--waybill", "WB-MAT-1", "--seal", "SEAL-MAT-1",
                 "--operator", "LIB-clerk", "--reason", "到馆拆箱")
        receive = write_json(inbox / "receive-mat.json", {
            "operation_id": "RC-MAT-1", "waybill_id": "WB-MAT-1",
            "operator": "LIB-clerk",
            "scans": [{"type": "volume", "barcode": "BK-1"},
                      {"type": "volume", "barcode": "BK-2"}],
        })
        receipt = cli_json(root, "handover", "receive", "--payload-file", str(receive))["receipt"]
        wb1 = cli_json(root, "handover", "waybill-show", "--waybill", "WB-MAT-1")["waybill"]
        check("receipt_unchanged_by_recall",
              receipt["received_barcodes"] == ["BK-1", "BK-2"]
              and wb1["manifest"][0]["acceptance_id"] == acceptance
              and wb1["status"] == "completed",
              json.dumps(receipt.get("received_barcodes")))

        # confirmation by the new custodian (library) works; studio is refused
        err = cli_reject(root, "materials", "confirm-disposition",
                         "--recall", "RCL-MIX-1", "--barcode", "BK-1",
                         "--hit", "TRT-BK-1@2", "--party", STUDIO)
        check("wrong_party_confirmation_rejected",
              err["error"]["type"] in ("MaterialsRejectionError", "MaterialsStateError"),
              err["error"]["type"])
        cli_json(root, "materials", "confirm-disposition",
                 "--recall", "RCL-MIX-1", "--barcode", "BK-1",
                 "--hit", "TRT-BK-1@2", "--party", LIBRARY, "--op", "MAT-OP-CONF-LIB")
        lib_view = cli_json(root, "materials", "recall-show", "--recall", "RCL-MIX-1")["impact"]
        bk1_lib = [v for v in lib_view["volumes"] if v["barcode"] == "BK-1"][0]
        check("library_confirms_after_receipt",
              bk1_lib["custodian"] == LIBRARY
              and bk1_lib["in_transit_waybill"] is None
              and bk1_lib["status"] == "confirmed",
              json.dumps(bk1_lib, ensure_ascii=False)[:400])

        # ---- 9b. Real-process races across the material/handover boundary --
        # BK-5 draws from the still-open RCL-RAW-A batch (RAW), while RCL-MIX-1
        # confirms out below; this keeps the race independent of earlier
        # confirmations on MIX-2026-01.
        cli_json(root, "materials", "record-usage", "--barcode", "BK-5",
                 "--treatment", "TRT-BK-5",
                 "--usage-json", '{"RAW-2026-A": 7}')
        cli_json(root, "handover", "package-create", "--package", "OUT-RACE-MAT",
                 "--kind", "outer", "--custodian", STUDIO)
        for barcode in ("BK-4", "BK-5"):
            cli_json(root, "handover", "package-add-volume", "--package", "OUT-RACE-MAT",
                     "--barcode", barcode, "--custodian", STUDIO)
        cli_json(root, "handover", "seal", "--package", "OUT-RACE-MAT",
                 "--seal", "SEAL-RACE-MAT", "--operator", "studio-packer")

        # One process opens a recall (on the raw batch BK-5 draws from) while
        # the other ships the package.  Whichever order the locks impose, the
        # result must be one complete serial order, and in that order BK-5
        # never ships with an unconfirmed hit: either the shipment committed
        # first (and the new recall then shows BK-5 pending in transit), or
        # the recall committed before the ship transaction read its facts
        # (and the gate refuses without moving custody).
        race_ship = write_json(inbox / "race-ship.json", {
            "operation_id": "WB-RACE-MAT", "sender": STUDIO, "carrier": CARRIER,
            "receiver": LIBRARY, "packages": ["OUT-RACE-MAT"],
            "volume_acceptances": {"BK-4": acceptance, "BK-5": acceptance},
            "operator": "race-clerk",
        })
        pa = run_cli_popen(root, "materials", "recall-open", "--batch", "RAW-2026-A",
                           "--recall", "RCL-RACE", "--reason", "并发召回",
                           "--manager", "STUDIO-manager")
        pb = run_cli_popen(root, "handover", "ship", "--payload-file", str(race_ship))
        out_a, err_a = pa.communicate(timeout=180)
        out_b, err_b = pb.communicate(timeout=180)
        ship_rc = pb.returncode
        ship_payload = json.loads(out_b) if ship_rc == 0 else json.loads(err_b)
        recall_rc = pa.returncode
        # Whatever the interleaving, the final state must be consistent:
        if ship_rc == 0:
            # The shipment committed; the recall's hit is unconfirmed but
            # came after the shipment fact, so BK-5 is pending in transit.
            b5 = cli_json(root, "handover", "volume-show", "--barcode", "BK-5")["volume"]
            u = cli_json(root, "materials", "recall-show", "--recall", "RCL-RACE")["impact"]
            b5_hit = [v for v in u["volumes"] if v["barcode"] == "BK-5"]
            check("race_ship_then_recall_consistent",
                  recall_rc == 0
                  and b5["custodian"] == CARRIER
                  and b5_hit and b5_hit[0]["status"] == "pending"
                  and b5_hit[0]["in_transit_waybill"]["waybill_id"] == "WB-RACE-MAT",
                  json.dumps({"ship": ship_rc, "recall": recall_rc,
                              "hit": b5_hit[0]["status"] if b5_hit else None},
                             ensure_ascii=False))
        else:
            # The ship was refused at the gate; no volume moved.  The refusal
            # names BK-5 and the recall(s) whose facts were already committed
            # when the ship transaction read the ledger (RCL-RAW-A predates it;
            # RCL-RACE may or may not have committed before the same read).
            reasons = [r for r in ship_payload["error"].get("reasons", [])
                       if r.get("code") == "recall_pending"]
            cited = {
                recall_id
                for reason in reasons
                for recall_id in reason.get("recall_ids", [reason.get("recall_id")])
            }
            check("race_recall_then_ship_rejected",
                  recall_rc == 0
                  and reasons
                  and "RCL-RAW-A" in cited
                  and {r["barcode"] for r in reasons} == {"BK-5"}
                  and cli_json(root, "handover", "volume-show", "--barcode", "BK-5")["volume"]["custodian"] == STUDIO
                  and all(wb["waybill_id"] != "WB-RACE-MAT"
                          for wb in cli_json(root, "handover", "waybills")["waybills"]),
                  json.dumps(reasons, ensure_ascii=False)[:400])

        # ---- 10. Idempotent replay and content conflict ------------------
        replay = cli_json(root, "materials", "batch-register", "--batch", "RAW-2026-A",
                          "--weight-mg", "1000", "--material", "小麦淀粉浆糊",
                          "--operator", "studio-storekeeper", "--op", "MAT-OP-RAW-A")
        check("operation_replay_returns_receipt",
              replay["idempotent_replay"] is True
              and replay["batch"]["initial_weight_mg"] == 1000)
        conflict = cli_reject(root, "materials", "batch-register", "--batch", "RAW-2026-A",
                              "--weight-mg", "9999", "--op", "MAT-OP-RAW-A")
        check("operation_conflict_rejected",
              conflict["error"]["type"] == "MaterialsConflictError",
              conflict["error"]["type"])

        # ---- 11. Restart: recover, query and replay -----------------------
        rec = cli_json(root, "recover")
        check("restart_recover_reports_materials",
              "materials_recovery" in rec
              and rec["materials_recovery"]["ok"] is True
              and rec["materials_recovery"]["batches"] >= 4,
              json.dumps(rec.get("materials_recovery", {}), ensure_ascii=False)[:300])
        after_restart = cli_json(root, "materials", "recall-show", "--recall", "RCL-RAW-A")["impact"]
        check("restart_impact_view_ok",
              after_restart["recall"]["status"] == "open"
              and after_restart["pending_barcodes"] == ["BK-5"]
              and after_restart["confirmed_barcodes"] == ["BK-1", "BK-2", "BK-3"]
              and cli_json(root, "materials", "balance", "--batch", "RAW-2026-A")["batch"]["balance_mg"] == 638,
              json.dumps({"pending": after_restart["pending_barcodes"],
                          "confirmed": after_restart["confirmed_barcodes"]}, ensure_ascii=False))
        replay_after = cli_json(root, "materials", "confirm-disposition",
                                "--recall", "RCL-MIX-1", "--barcode", "BK-1",
                                "--hit", "TRT-BK-1@2", "--party", LIBRARY,
                                "--op", "MAT-OP-CONF-LIB")
        check("restart_replays_confirmation_receipt",
              replay_after.get("idempotent_replay") is True
              and replay_after["recall_id"] == "RCL-MIX-1")

        materials_overview = cli_json(root, "materials", "overview")["overview"]
        check("materials_overview_counts",
              materials_overview["batches"] == 4
              and materials_overview["recalls"] == 3
              and set(materials_overview["open_recalls"]) == {"RCL-RAW-A", "RCL-MIX-1", "RCL-RACE"},
              json.dumps(materials_overview, ensure_ascii=False))

    except AssertionError as exc:
        report = {
            "ok": False,
            "error": str(exc),
            "assertions": assertions,
            "root": str(root),
        }
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
        print(f"[materials] WORKFLOW FAILED: {exc}", file=sys.stderr)
        return 1

    report = {
        "ok": True,
        "root": str(root),
        "assertions": assertions,
        "acceptance_id": acceptance,
        "recalls": ["RCL-RAW-A", "RCL-MIX-1", "RCL-RACE"],
        "batches": ["RAW-2026-A", "RAW-2026-B", "MIX-2026-01", "MIX-2026-02"],
        "waybills": ["WB-MAT-1", "WB-MAT-3"],
        "materials_overview": materials_overview,
    }
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    print(f"[materials] all {len(assertions)} checks passed; report root={root}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
