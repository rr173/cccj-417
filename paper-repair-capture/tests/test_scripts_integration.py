"""End-to-end script checks for real processes and the 100k-file proof."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


class ScriptIntegrationTests(unittest.TestCase):
    def run_script(self, name: str, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / name), *args],
            cwd=ROOT,
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
        )

    def test_two_process_concurrency_script(self) -> None:
        with tempfile.TemporaryDirectory(prefix="capture-script-conc-") as tmp:
            proc = self.run_script(
                "concurrency_check.py",
                "--root",
                str(Path(tmp) / "root"),
                "--rounds",
                "1",
                "--photos-per-page",
                "4",
                "--size",
                "16",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn('"ok": true', proc.stdout)

    def test_real_process_fault_restart_script(self) -> None:
        with tempfile.TemporaryDirectory(prefix="capture-script-fault-") as tmp:
            proc = self.run_script(
                "process_fault_check.py",
                "--root",
                str(Path(tmp) / "root"),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn('"ok": true', proc.stdout)
            self.assertIn("crashed worker returncode=42", proc.stdout)

    def test_materials_recall_workflow_script(self) -> None:
        with tempfile.TemporaryDirectory(prefix="capture-script-materials-") as tmp:
            proc = self.run_script(
                "materials_recall_check.py",
                "--root",
                str(Path(tmp) / "root"),
                timeout=300,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn('"ok": true', proc.stdout)
            self.assertIn("all 37 checks passed", proc.stderr)

    def test_fast_path_script_with_small_decoy_pool(self) -> None:
        with tempfile.TemporaryDirectory(prefix="capture-script-fast-") as tmp:
            proc = self.run_script(
                "fast_path_check.py",
                "--root",
                str(Path(tmp) / "root"),
                "--decoy-count",
                "500",
                "--shards",
                "10",
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn('"ok": true', proc.stdout)
            self.assertIn('"decoy_listing_hits": []', proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
