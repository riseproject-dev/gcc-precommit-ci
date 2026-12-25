import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from completed_comparison import completed_run


class CompletedComparisonTests(unittest.TestCase):
    def setUp(self):
        self.repo = "riseproject-dev/gcc-precommit-ci"
        self.name = "completed-comparison-123-abc-42-tip-false"
        self.artifact = {
            "name": self.name,
            "expired": False,
            "workflow_run": {"id": 5, "head_sha": "ci"},
        }
        self.run = {
            "event": "schedule",
            "path": ".github/workflows/downtime-runner.yaml",
            "head_branch": "main",
            "head_repository": {"full_name": self.repo},
        }
        self.job = {
            "name": "patch_matrix (example, 123) / Record scheduled result 123-abc-42-tip-false",
            "labels": ["ubuntu-24.04"],
            "conclusion": "success",
        }

    def lookup(self, reporting="false", tip="tip", producer="42"):
        def get(url):
            path = urlsplit(url).path
            if path == "actions/artifacts":
                params = parse_qs(urlsplit(url).query)
                return {
                    "artifacts": (
                        [self.artifact] if params["name"] == [self.name] else []
                    )
                }
            if path == "actions/runs/5":
                return self.run
            self.assertEqual(path, "actions/runs/5/jobs")
            return {"jobs": [self.job]}

        return completed_run(
            get, self.repo, "main", "ci", "123", "abc", producer, tip, reporting
        )

    def test_verified_scheduled_result_can_be_reused(self):
        for workflow in ("patchworks", "downtime-runner"):
            self.run["path"] = f".github/workflows/{workflow}.yaml"
            self.assertEqual(self.lookup(), 5)

    def test_a_second_producer_for_the_same_sha_requires_a_fresh_comparison(self):
        self.assertIsNone(self.lookup(producer="43"))

    def test_shadow_receipt_does_not_suppress_patchwork_publication(self):
        self.assertIsNone(self.lookup(reporting="true"))

    def test_apply_failure_is_a_separate_report_for_the_same_revisions_only(self):
        self.name = self.artifact["name"] = (
            "reported-apply-failure-123-abc-42-tip-false"
        )
        self.assertIsNone(self.lookup())  # Mismatched job
        self.job["name"] = (
            "patch_matrix (example, 123) / Record application failure 123-abc-42-tip-false"
        )
        self.assertEqual(self.lookup(), 5)
        self.assertIsNone(self.lookup(tip="later"))
        self.assertIsNone(self.lookup(reporting="true"))
        self.job["labels"].append("self-hosted")
        self.assertIsNone(self.lookup())
        self.job["labels"].pop()
        self.job["conclusion"] = "skipped"
        self.assertIsNone(self.lookup())

    def test_new_tip_and_other_patch_reports_do_not_suppress_work(self):
        self.assertIsNone(self.lookup(tip="later"))
        self.job["name"] = self.job["name"].replace("123", "124")
        self.assertIsNone(self.lookup())

    def test_untrusted_or_stale_receipt_does_not_suppress_work(self):
        for data, key, value in (
            (self.artifact, "expired", True),
            (self.artifact["workflow_run"], "head_sha", "old"),
            (self.run, "head_branch", "other"),
            (self.run, "event", "pull_request"),
            (self.run, "path", ".github/workflows/staging.yaml"),
            (self.run["head_repository"], "full_name", "other/repo"),
            (self.job, "labels", ["self-hosted"]),
            (self.job, "conclusion", "cancelled"),
        ):
            with self.subTest(key=key, value=value):
                original = data[key]
                data[key] = value
                self.assertIsNone(self.lookup())
                data[key] = original
