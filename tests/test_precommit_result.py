import json
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from precommit_result import compact_evidence, partial_ice, render


class ResultTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "evidence").mkdir()
        (self.root / "evidence/evidence.md").write_text("Evidence rows")
        (self.root / "temp_comment.md").write_text(
            "---\ntitle: Patch status\n---\n\n# Summary\n|New Failures|gcc|g++|\n"
        )
        (self.root / "labels.txt").write_text("")
        self.set_verdict()

    def set_verdict(self, confirmed=0, unverified=0, complete=True):
        (self.root / "evidence/verdict.json").write_text(
            json.dumps(
                dict(confirmed=confirmed, unverified=unverified, complete=complete)
            )
        )

    def test_partial_ice_requires_candidate_only_gaps_and_matched_board(self):
        raw = self.root / "evidence/evidence.md"
        gap = "- linux rv32gcv ilp32d, gfortran: no candidate results for <code>ieee.exp</code> on <code>sim</code>"
        case = "linux rv32gcv ilp32d, gfortran <code>sim</code> <code>dg.exp</code> <code>test.f90 -O"
        crash = f"- For review, FAIL × 1 (no matching baseline outcome): {case} (internal compiler error: Segmentation fault)</code>"
        fail = f"- PASS → FAIL × 1: {case} (test for excess errors)</code>"

        def check(gaps, details):
            raw.write_text(f"### Incomplete test coverage\n\n{gaps}\n\n{details}\n")
            return partial_ice(raw)

        rows = crash + "\n" + fail
        self.assertTrue(check(gap, rows))
        for other in (
            "- linux rv32gcv ilp32d: missing baseline raw archive",
            "- linux rv32gcv ilp32d: missing candidate raw archive",
            "- linux rv32gcv ilp32d, gfortran: missing complete DejaGnu summary",
            gap.replace("sim", "other"),
        ):
            self.assertFalse(check(gap + "\n" + other, rows))
        for details in (
            crash,
            fail,
            rows.replace("gfortran", "gcc", 1),
            rows.replace("sim", "other", 1),
        ):
            self.assertFalse(check(gap, details))

    def test_complete_known_failures_are_success(self):
        (self.root / "labels.txt").write_text("resolved-regressions")
        state, _, labels = render(self.root, True, True, True)
        self.assertEqual(state, "success")
        self.assertEqual(labels, "resolved-regressions")

    def test_identical_boards_preserve_multiplicity_and_raw_evidence(self):
        rows = []
        for arch in ("rv32gcv", "rv64gcv"):
            for flag in ("-O2", "-O3"):
                rows.append(
                    f"- PASS → FAIL × 2 (1 timed out): linux {arch} lp64d, gcc <code>board-{arch}</code> <code>rvv.exp</code> <code>case.c {flag} scan</code>"
                )
            rows.append(f"- [baseline and candidate for {arch}](link-{arch})")
        raw = "\n".join(
            [
                "### Incomplete test coverage",
                "A missing board",
                *rows,
                "- For review, ERROR × 1",
            ]
        )
        self.set_verdict(confirmed=8, unverified=1, complete=False)
        source = self.root / "evidence/evidence.md"
        source.write_text(raw)
        state, _, labels = render(self.root, True, True, True)
        self.assertEqual((state, labels), ("fail", "invalid,new-regressions"))
        self.assertEqual(source.read_text(), raw)
        body = (self.root / "comment.md").read_text()
        self.assertIn("8 PASS → FAIL transitions (4 per board)", body)
        self.assertEqual(body.count("- 2 × "), 2)
        self.assertEqual(body.count("(1 timed out)"), 2)
        for arch in ("rv32gcv", "rv64gcv"):
            self.assertIn(f"link-{arch}", body)
            self.assertIn(f"board-{arch}", body)
        self.assertIn("A missing board", body)
        self.assertIn("For review, ERROR × 1", body)

    def test_only_identical_test_lists_are_compacted(self):
        first = "- PASS → FAIL × 1: linux rv64gcv lp64d, gcc <code>board</code> <code>rvv.exp</code> <code>case.c -O2</code>"
        second = first.replace("linux", "newlib")
        raw = first + "\n" + second
        self.assertEqual(compact_evidence(raw, 3), raw)
        for other in (
            second.replace("-O2", "-O3"),
            second.replace("rvv.exp", "dg.exp"),
            second.replace(", gcc ", ", g++ "),
            second.replace("1:", "1 (1 timed out):"),
            second.replace("× 1", "× 2"),
            second.replace("× 1", "?"),
        ):
            body = first + "\n" + other
            self.assertEqual(compact_evidence(body, 3 if "× 2" in other else 2), body)

    def test_unverified_observation_is_visible_and_warns(self):
        self.set_verdict(unverified=1)
        (self.root / "labels.txt").write_text("new-regressions")
        state, _, labels = render(self.root, True, True, True)
        self.assertEqual((state, labels), ("warning", ""))
        body = (self.root / "comment.md").read_text()
        self.assertIn("Evidence rows", body)
        self.assertIn("Newly observed results|gcc|", body)
        self.assertNotIn("|New Failures|", body)

    def test_unexplained_difference_between_filtered_and_raw_reports(self):
        (self.root / "labels.txt").write_text("new-regressions")
        state, _, labels = render(self.root, True, True, True)
        self.assertEqual((state, labels), ("warning", "invalid"))
        self.assertIn("could not be matched", (self.root / "comment.md").read_text())

    def test_confirmed_result_survives_partial_matrix(self):
        self.set_verdict(confirmed=2, complete=False)
        (self.root / "labels.txt").write_text("build-failure")
        state, description, labels = render(self.root, False, True, True)
        self.assertEqual(state, "fail")
        self.assertIn("incomplete coverage", description)
        self.assertEqual(labels, "build-failure,invalid,new-regressions")

    def test_failed_worker_blocks_success_without_hiding_verified_regressions(self):
        self.assertEqual(
            render(self.root, True, True, True, workers_ok=False)[::2],
            ("warning", "invalid"),
        )
        self.set_verdict(confirmed=1)
        self.assertEqual(
            render(self.root, True, True, True, workers_ok=False)[::2],
            ("fail", "invalid,new-regressions"),
        )

    def test_large_issue_keeps_gaps_examples_and_counts_without_trimming_the_artifact(
        self,
    ):
        row = "- PASS → FAIL × 2: linux rv64gcv lp64d, gfortran <code>sim</code> <code>rvv.exp</code> <code>case.f90</code>"
        diagnostic = row.replace(
            "case.f90", "case.f90 (internal compiler error: example)"
        )
        raw = (
            "Revision\n\n### Incomplete test coverage\n\n- missing driver\n\n"
            + (row + "\n") * 500
            + diagnostic
        )
        source = self.root / "evidence/evidence.md"
        source.write_text(raw)
        self.set_verdict(confirmed=1002, complete=False)
        (self.root / "temp_comment.md").write_text(
            "title\n---\n" + "legacy row\n" * 1000
        )
        state, _, labels = render(self.root, True, True, True)
        self.assertEqual((state, labels), ("fail", "invalid,new-regressions"))
        text = (self.root / "comment.md").read_text()
        self.assertLess(len(text), 2000)
        for label in (
            "missing driver",
            "case.f90",
            "gfortran · 1,002",
            "internal compiler error",
            "summary and log artifacts",
        ):
            self.assertIn(label, text)
        self.assertEqual(source.read_text(), raw)
        self.assertNotIn("gfortran · 1,002", compact_evidence(raw, 1003))
        # No coverage section, and the first row must still count.
        self.assertIn(
            "gfortran · 1,000", compact_evidence("OK\n\n" + (row + "\n") * 500, 1000)
        )

    def test_execution_regression_survives_a_large_compiler_failure(self):
        board = "linux rv64gc lp64d, gfortran <code>sim</code> <code>dg.exp</code>"
        compile_failure = (
            f"- PASS → FAIL × 1: {board} <code>case.f90 (test for excess errors)</code>"
        )
        diagnostic = f"- For review, FAIL × 1 (no matching baseline outcome): {board} <code>case.f90 (internal compiler error: example)</code>"
        execution = f"- PASS → FAIL × 2 (1 timed out): {board} <code>other.f90 -O3 -g  execution test</code>"
        body = "\n".join(
            [
                "Revision\n\n### Incomplete test coverage\n\n- missing driver\n",
                diagnostic,
                *([compile_failure] * 100),
                execution,
                f"- For review, FAIL × 1 (no matching baseline outcome): {board} <code>unmatched.f90 execution test</code>",
            ]
        )
        self.set_verdict(confirmed=102, unverified=2, complete=False)
        (self.root / "evidence/evidence.md").write_text(body)
        state, description, labels = render(self.root, True, True, True)
        self.assertEqual((state, labels), ("fail", "invalid,new-regressions"))
        self.assertIn("102 verified PASS to FAIL", description)
        text = (self.root / "comment.md").read_text()
        self.assertIn("gfortran · 102", text)
        self.assertIn("missing driver", text)
        self.assertIn(diagnostic, text)
        self.assertIn("Execution test failures", text)
        self.assertEqual(text.count(execution), 1)
        self.assertNotIn("unmatched.f90", text)
        self.assertNotIn("Execution test failures", compact_evidence(body, 103))

    def test_execution_examples_are_bounded_and_counted_once(self):
        rows = [
            f"- PASS → FAIL × 1: newlib rv32gc ilp32d, gcc <code>sim</code> <code>dg.exp</code> <code>case-{n}.c execution test</code>"
            for n in range(100)
        ]
        text = compact_evidence("Revision\n\n" + "\n".join(rows), len(rows))
        self.assertIn("gcc · 100", text)
        self.assertEqual(text.count("execution test</code>"), 3)
        self.assertIn("100 of the verified transitions", text)
        self.assertNotIn("### Examples", text)
        self.assertLess(len(text), 1500)

    def test_incomplete_inputs_never_report_success(self):
        for flags in ((False, True, True), (True, False, True), (True, True, False)):
            with self.subTest(flags=flags):
                state, _, labels = render(self.root, *flags)
                self.assertEqual((state, labels), ("warning", "invalid"))
        self.set_verdict(complete=False)
        self.assertEqual(render(self.root, True, True, True)[0], "warning")

    def test_build_failure_is_distinguished_from_regression(self):
        (self.root / "labels.txt").write_text("build-failure")
        state, description, labels = render(self.root, True, True, True)
        self.assertEqual(state, "warning")
        self.assertIn("build failure", description)
        self.assertEqual(labels, "build-failure,invalid")

    def test_missing_or_malformed_evidence(self):
        p = self.root / "evidence/verdict.json"
        p.unlink()
        self.assertEqual(render(self.root, True, True, True)[0], "warning")
        for raw in (
            "{}",
            "not JSON",
            '{"confirmed":true,"unverified":0,"complete":true}',
        ):
            with self.subTest(raw=raw):
                p.write_text(raw)
                self.assertEqual(render(self.root, True, True, True)[0], "warning")

    def test_missing_aggregate_preserves_verified_rows(self):
        self.set_verdict(confirmed=1)
        (self.root / "temp_comment.md").unlink()
        state, _, labels = render(self.root, True, True, True)
        self.assertEqual((state, labels), ("fail", "invalid,new-regressions"))
        self.assertIn("Evidence rows", (self.root / "comment.md").read_text())


if __name__ == "__main__":
    unittest.main()
