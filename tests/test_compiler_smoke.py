import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import compiler_smoke


class SmokeTests(unittest.TestCase):
    def test_matrix_and_language_coverage(self):
        for mode, target, count in (
            ("linux", "rv64gcv-lp64d", 6),
            ("linux", "rv64gc_zba_zbb_zbc_zbs-lp64d", 6),
            ("newlib", "rv64gcv-lp64d", 8),
        ):
            commands = [cmd for cmd, _ in compiler_smoke.checks(mode, target)]
            self.assertEqual(len(commands), count)
            self.assertEqual(any("f95" in cmd for cmd in commands), mode == "linux")
            self.assertTrue(all("-S" in cmd for cmd in commands))

    def test_early_failure_does_not_skip_siblings_or_full_suite(self):
        with patch(
            "subprocess.run",
            side_effect=[subprocess.TimeoutExpired("gcc", 10)] + [None] * 5,
        ) as run:
            self.assertEqual(compiler_smoke.main("linux", "rv64gcv-lp64d"), 1)
            self.assertEqual(run.call_count, 6)
        worker = (ROOT / ".github/workflows/regression-worker.yaml").read_text()
        block = worker.split("  run-on-self-hosted:\n")[1]
        self.assertLess(block.index("Build gcc"), block.index("compiler_smoke.py"))
        self.assertLess(block.index("compiler_smoke.py"), block.index("Run Testsuite"))
        self.assertIn(
            "continue-on-error: true",
            block.split("Check the new compilers")[1].split("compiler_smoke.py")[0],
        )
