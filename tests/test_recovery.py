"""A historical patch needs evidence from the trusted hosted workflow."""

from datetime import datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zipfile import BadZipFile, ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import recovery


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.repo = "riseproject-dev/gcc-precommit-ci"
        self.run = dict(
            head_branch="main",
            head_repository={"full_name": self.repo},
            event="schedule",
            path=recovery.DOWNTIME,
            conclusion="success",
        )
        self.target = dict(patch_id="123", patch_name="456-example-1")
        self.job = dict(
            name="patch_matrix (456-example-1, 123) / Record scheduled result 123-"
            + "a" * 40
            + "-"
            + "b" * 40
            + "-false",
            labels=["ubuntu-24.04"],
            conclusion="success",
        )
        self.jobs = [self.job]
        self.expired = False
        self.requests = []

    def get(self, url):
        self.requests.append(url)
        path = urlsplit(url).path
        params = parse_qs(urlsplit(url).query)
        if path == "actions/artifacts":
            return {
                "artifacts": [
                    dict(
                        id=42,
                        name=params["name"][0],
                        expired=self.expired,
                        workflow_run={"id": 1234},
                    )
                ]
            }
        if path == "actions/runs/1234":
            return self.run
        self.assertEqual(path, "actions/runs/1234/jobs")
        self.assertEqual(params["filter"], ["latest"])
        i = int(params["page"][0]) - 1
        return {"jobs": self.jobs[100 * i : 100 * (i + 1)]}

    def missing(self):
        return recovery.missing_targets(self.get, self.repo, "main", [self.target])

    def test_bounded_windows_catch_up_without_skipping_a_day(self):
        now = datetime(2026, 12, 17, 2, tzinfo=timezone.utc)
        start = datetime(2026, 11, 30, 12)
        self.assertEqual(
            recovery.window(start, now), (start, datetime(2026, 12, 1, 12))
        )
        self.assertEqual(
            recovery.window(None, now),
            (datetime(2026, 12, 15, 12), datetime(2026, 12, 16, 12)),
        )
        self.assertIsNone(recovery.window(datetime(2026, 12, 16, 12), now))
        with self.assertRaises(ValueError):
            recovery.window(datetime(2027, 1, 1), now)

    def test_checkpoint_must_be_successful_and_corrupt_data_stops_scan(self):
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr("end_date.txt", "2026-11-30T12:00:00\n")

        def checkpoint(download):
            return recovery.last_checkpoint(self.get, download, self.repo, "main")

        self.assertEqual(
            checkpoint(lambda _: data.getvalue()), datetime(2026, 11, 30, 12)
        )
        with self.assertRaises(OSError):
            checkpoint(lambda _: (_ for _ in ()).throw(OSError("download failed")))
        with self.assertRaises(BadZipFile):
            checkpoint(lambda _: b"bad checkpoint")
        self.run["conclusion"] = "failure"
        self.assertIsNone(checkpoint(self.fail))
        self.run.update(conclusion="success", path=".github/workflows/patchworks.yaml")
        self.assertIsNone(checkpoint(self.fail))

    def test_completed_sibling_counts_even_if_another_patch_failed(self):
        self.run.update(conclusion="failure", path=".github/workflows/patchworks.yaml")
        self.jobs = [dict(self.job, conclusion="skipped")] * 100 + self.jobs
        self.assertEqual(self.missing(), [])
        self.assertTrue(any("page=2" in r for r in self.requests))

    def test_apply_failure_requires_specific_report_step_and_numeric_id(self):
        step = dict(name="Report patch failed to apply anywhere", conclusion="success")
        self.job.update(name="patch_matrix (456-example-1, 123) / apply", steps=[step])
        self.assertEqual(self.missing(), [])
        step["conclusion"] = "skipped"
        self.assertEqual(self.missing(), [self.target])
        step["conclusion"] = "success"
        self.target["patch_id"] = "124"
        self.assertEqual(self.missing(), [self.target])

    def test_untrusted_or_incomplete_results_never_suppress_recovery(self):
        for mapping, key, value in (
            (self.run, "event", "workflow_dispatch"),
            (self.run, "path", ".github/workflows/staging.yaml"),
            (self.run, "head_branch", "other"),
            (self.run["head_repository"], "full_name", "other/repo"),
            (self.job, "labels", ["self-hosted", "ubuntu-24.04"]),
            (self.job, "conclusion", None),
            (self.job, "conclusion", "cancelled"),
            (self.job, "name", self.job["name"].replace("123-", "124-")),
        ):
            with self.subTest(key=key, value=value), patch.dict(mapping, {key: value}):
                self.assertEqual(self.missing(), [self.target])
        self.expired = True
        self.assertEqual(self.missing(), [self.target])

    def test_publication_and_explicit_replays_keep_their_candidates(self):
        for flag, attempt in (("true", "1"), ("TRUE", "1"), ("false", "2")):
            with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ,
                {
                    "GITHUB_REPOSITORY": self.repo,
                    "GITHUB_REF_NAME": "main",
                    "GITHUB_RUN_ATTEMPT": attempt,
                    "GITHUB_OUTPUT": tmp + "/out",
                    "PATCHWORK_REPORTING_ENABLED": flag,
                },
            ), patch.object(sys, "argv", ["recovery.py", "matrix"]), patch.object(
                recovery, "patch_targets", return_value=[self.target]
            ), patch.object(
                recovery, "missing_targets"
            ) as lookup:
                recovery.main()
                lookup.assert_not_called()
                self.assertEqual(
                    json.loads(Path(tmp + "/out").read_text().split("=", 1)[1]),
                    [self.target],
                )

    def test_long_series_cannot_queue_all_prefixes_in_one_poll(self):
        workflows = ROOT / ".github/workflows"
        for path, limit in (("patchworks.yaml", 2), ("downtime-runner.yaml", 1)):
            body = (workflows / path).read_text()
            self.assertIn(
                f"max-parallel: {limit}", body.split("\n  patch_matrix:\n")[1]
            )
        nightly = (workflows / "downtime-runner.yaml").read_text()
        self.assertNotIn("precommit-patchwork-fetch-", nightly)
        self.assertNotIn("|| true", nightly)
