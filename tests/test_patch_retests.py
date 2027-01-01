import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from patch_retests import group_reports, summary


def issue(number, series=72987, position=1, patch=154111, labels=()):
    return dict(
        number=number,
        user={"login": "github-actions[bot]"},
        state="open",
        title=f"Patch Status {series}-test-{position}",
        body=f"Applied patches: 1 -> {position}\r\n"
        f"Associated series: https://patchwork.sourceware.org/project/gcc/list/?series={series}\r\n"
        f"Patch id: {patch}\r\n",
        labels=[dict(name=name) for name in labels],
    )


class PatchRetests(unittest.TestCase):
    def test_retests_keep_all_labels_and_earlier_failures(self):
        rows = [
            issue(927, labels=["new-regressions"]),
            issue(928, labels=["resolved-regressions"]),
            issue(929, labels=["invalid", "staging"]),
            issue(928, labels=["resolved-regressions"]),
        ]
        result = group_reports(rows)
        self.assertEqual(result["reports"], 3)
        (group,) = result["retests"]
        self.assertEqual([r["issue"] for r in group["reports"]], [929, 928, 927])
        text = "\n".join(summary("owner/repo", result))
        self.assertIn("issues/927) (new-regressions)", text)
        self.assertIn("issues/929) (staging, invalid)", text)
        self.assertIn("issues/928)", text)

    def test_requires_the_same_patch_and_series_prefix(self):
        result = group_reports(
            [issue(1), issue(2, series=6), issue(3, position=2), issue(4, patch=2)]
        )
        self.assertFalse(result["retests"])
        self.assertEqual(result["prefixes"], 4)

    def test_non_reports_and_ambiguous_data(self):
        rows = [
            issue(1),
            dict(issue(2), user={"login": "contributor"}),
            dict(issue(3), pull_request={}),
            dict(issue(4), state="closed"),
            dict(issue(5), body=None),
            dict(issue(6), body=issue(6)["body"] + "Patch id: 1\n"),
            dict(issue(7), title="Patch Status 2-test-1"),
            dict(issue(8), title="Patch Status 72987-test-5"),
        ]
        result = group_reports(rows)
        self.assertEqual(result["reports"], 1)
        self.assertEqual(result["skipped"], [5, 6, 7, 8])
        self.assertFalse(result["retests"])
