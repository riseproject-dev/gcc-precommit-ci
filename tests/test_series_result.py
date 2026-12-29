import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from precommit_result import review_summary
import report_series
from series_result import comparison, TARGETS, verdict_for

BASELINE = "a" * 40
URL = "https://github.com/riseproject-dev/gcc-precommit-ci/issues/13#issuecomment-20"
BOARD = "linux rv32gcv ilp32d"
TEST = f"{BOARD}, gcc <code>sim</code> <code>gcc.dg.exp</code> <code>test.c</code>"


def evidence(failures=(), reviews=()):
    n = sum(count for count, _ in failures)
    verdict = dict(confirmed=n, unverified=len(reviews), complete=True)
    lines = [
        "## Verified testsuite comparison",
        "",
        f"Baseline <code>{BASELINE}</code> · patched GCC <code>{'b'*40}</code>",
        "",
        f"Confirmed PASS → FAIL: {n}. Newly observed results needing review: {len(reviews)}.",
        *(f"- PASS → FAIL × {count}: {case}" for count, case in failures),
        *(
            f"- For review, {kind} × 1 (no matching baseline outcome): {TEST}"
            for kind in reviews
        ),
        *(
            f"- {target}: [baseline sums](https://github.com/riseproject-dev/gcc-postcommit-ci/actions/runs/11/artifacts/{i}) · [candidate sums](https://github.com/riseproject-dev/gcc-precommit-ci/actions/runs/22/artifacts/555)"
            for i, target in enumerate(sorted(TARGETS), 10)
        ),
    ]
    return verdict, "\n".join(lines)


def compare(failures=(), reviews=()):
    return comparison(*evidence(failures, reviews), URL, BASELINE, "11", "22")


class ComparisonTests(unittest.TestCase):
    def test_inherited_and_final_results(self):
        prev = compare([(8, TEST)])
        cur = compare([(6, TEST)])
        for index, prior, expected in (
            (1, None, "fail"),
            (2, None, "fail"),
            (2, prev, "warning"),
            (3, prev, "fail"),
        ):
            result, note = verdict_for(index, 3, cur, prior)
            self.assertEqual(result["state"], expected)
            if prior:
                self.assertIn("+0/-2", result["description"])
                self.assertIn(URL, note)
        self.assertIn("whole series", note)

    def test_equal_counts_can_hide_new_regressions(self):
        prev = compare([(8, TEST)])
        for change in ("new.c", "test.c -O2"):
            cur = compare([(7, TEST), (1, TEST.replace("test.c", change))])
            result, _ = verdict_for(2, 3, cur, prev)
            self.assertEqual(result["state"], "fail")
            self.assertIn("+1/-1", result["description"])

    def test_different_artifact_or_baseline_never_downgrades(self):
        cur = compare([(1, TEST)])
        for key, value in (("sources", {}), ("baseline", "c" * 40)):
            prev = compare([(1, TEST)])
            setattr(prev, key, value)
            self.assertEqual(verdict_for(2, 3, cur, prev)[0]["state"], "fail")

    def test_coverage_and_identity(self):
        v, text = evidence([(2, TEST)])
        for data, doc in (
            (dict(v, complete=False), text),
            (dict(v, confirmed=True), text),
            (v, text.replace("× 2", "× 1")),
            (v, text.replace("/11/", "/12/")),
            (v, text.replace("/22/", "/33/")),
            (v, text.rsplit("\n", 1)[0]),
            (v, text + "\n" + text.splitlines()[-1]),
            (v, text.replace(BASELINE, "d" * 40)),
        ):
            with self.assertRaises(ValueError):
                comparison(data, doc, URL, BASELINE, 11, 22)

    def test_review_is_not_a_verified_regression(self):
        outcomes = ["FAIL", "UNRESOLVED", "XPASS"]
        report, _ = verdict_for(1, 1, compare(reviews=outcomes), None)
        self.assertEqual(report["state"], "warning")
        self.assertIn("1 FAIL, 1 UNRESOLVED, 1 XPASS", report["description"])
        self.assertIn(
            "test.c</code> × 2", review_summary(evidence(reviews=outcomes)[1], 3)
        )
        self.assertEqual(verdict_for(1, 1, compare(), None)[0]["state"], "success")

    def test_only_the_bot_report_for_this_run_can_supply_evidence(self):
        v, text = evidence()
        out = io.BytesIO()
        with ZipFile(out, "w") as z:
            z.writestr("verdict.json", json.dumps(v))
            z.writestr("evidence.md", text)
        meta = {"workflow_run": {"id": 22}, "expired": False, "size_in_bytes": 500}
        comment = dict(
            html_url=URL,
            id=20,
            user={"login": "github-actions[bot]"},
            body="## Testsuite Status\n\n**Complete testsuite comparison found no new regressions.**\n\n"
            "[Complete comparison evidence](https://github.com/riseproject-dev/gcc-precommit-ci/actions/runs/22/artifacts/77)\n",
        )
        name = "1-RISCV-1"
        web = "https://patchwork.sourceware.org/project/gcc/patch/example/"
        series = {
            "1": dict(
                id=1, total=1, received_all=True, patches=[dict(id=3, web_url=web)]
            )
        }
        issue = dict(
            number=13,
            labels=[],
            body=(
                "Applied patches: 1 -> 1\nAssociated series: https://patchwork.sourceware.org/project/gcc/list/?series=1\n"
                f"Last patch applied: {web}\nPatch id: 3"
            ),
        )
        args = (
            dict(patch_name=name, patch_id="3"),
            {"Patch Status " + name: [issue]},
            series,
            BASELINE,
            11,
            22,
        )
        with patch.object(
            report_series, "gh", side_effect=[[comment], meta, out.getvalue()]
        ):
            self.assertEqual(report_series.collect(*args)[0], ("1", 1))
        with patch.object(
            report_series, "gh", return_value=[dict(comment, user={"login": "other"})]
        ):
            self.assertIsNone(report_series.collect(*args))
        with self.assertRaises(ValueError):
            report_series.load_evidence(comment, BASELINE, 11, 33)
        issue["labels"] = [{"name": "invalid"}]
        self.assertIsNone(report_series.collect(*args))
        issue["labels"] = []
        series["1"]["patches"][0]["id"] = 9
        with self.assertRaises(ValueError):
            report_series.collect(*args)

    def test_out_of_order_reports_and_missing_prefix(self):
        row = compare([(1, TEST)])
        rows = {("123", i): (i, 5, row, {}) for i in (4, 2, 1)}
        with patch.object(report_series, "annotate"):
            reports = list(report_series.prepare(rows, io.StringIO()))
        self.assertEqual(
            [(i, r["state"]) for i, r in reports],
            [(1, "fail"), (2, "warning"), (4, "fail")],
        )
