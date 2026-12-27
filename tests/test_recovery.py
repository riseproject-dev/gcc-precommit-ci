"""A historical patch needs evidence from the trusted hosted workflow."""

from datetime import datetime, timedelta, timezone
from contextlib import chdir
from io import BytesIO, StringIO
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
        if path == "actions/workflows/downtime-runner.yaml/runs":
            return {"workflow_runs": []}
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

    def test_run_scoped_receipt_also_counts_for_shadow_recovery(self):
        self.job["name"] = self.job["name"].replace("-" + "b" * 40, "-42-" + "b" * 40)
        self.assertEqual(self.missing(), [])

    def held_job(self):
        self.run.update(conclusion="failure")
        return dict(
            name="patch_matrix (456-example-1, 123) / summarize / generate-issues",
            labels=["ubuntu-24.04"],
            conclusion="failure",
            steps=[
                dict(name="Update test report comment", conclusion="success"),
                dict(name="Publish testsuite verdict", conclusion="success"),
                dict(name="Record partial ICE for patch 123", conclusion="success"),
                dict(
                    name="Keep incomplete comparisons in the recovery window",
                    conclusion="failure",
                ),
            ],
        )

    def past_attempts(self, ids, targets, latest=None, **kwargs):
        def get(url):
            if url.startswith("actions/artifacts?"):
                record = self.get(url)["artifacts"][0]
                return {
                    "artifacts": [dict(record, workflow_run={"id": i}) for i in ids]
                }
            if latest and "runs/3456/jobs" in url:
                return {"jobs": [latest]}
            return self.get(
                url.replace("runs/2345", "runs/1234").replace("runs/3456", "runs/1234")
            )

        return recovery.missing_targets(get, self.repo, "main", targets, **kwargs)

    def test_hold_requires_two_distinct_hosted_ice_reports_and_preserves_links(self):
        self.jobs = [self.held_job()]
        for ids in [[1234], [1234, 1234]]:
            self.assertEqual(self.past_attempts(ids, [self.target]), [self.target])
        # A new recovery run must still pair with a report from the old matrix.
        workflow = (
            (ROOT / recovery.DOWNTIME).read_text().split("\n  patch_matrix:\n")[1]
        )
        template = "patch_matrix (recovery, ${{ matrix.patch_id }})"
        self.assertIn(f"    name: {template}\n", workflow)
        latest = self.held_job()
        prefix = template.replace("${{ matrix.patch_id }}", self.target["patch_id"])
        latest["name"] = f"{prefix} / summarize / generate-issues"
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.dict(
            os.environ,
            {
                "GITHUB_STEP_SUMMARY": "summary",
                "START": "a",
                "END": "b",
                "GITHUB_REPOSITORY": self.repo,
            },
        ):
            deferred = []
            self.assertEqual(
                self.past_attempts(
                    [1234, 3456], [self.target], latest, deferred=deferred
                ),
                [],
            )
            recovery.record_queue(
                [], deferred, groups=recovery.review_groups([self.target], deferred)
            )
            summary = Path("summary").read_text()
            self.assertIn("patch 123", summary)
            self.assertIn("Series 456", summary)
            for run in ("1234", "3456"):
                self.assertIn("/actions/runs/" + run, summary)

    def test_download_failure_without_artifact_rotates_and_cannot_hold(self):
        run = dict(self.run, id=3456, conclusion="failure")
        job = dict(
            name="patch_matrix (recovery, 123) / download_patches",
            labels=["ubuntu-24.04"],
            conclusion="failure",
        )
        other = dict(patch_name="456-example-2", patch_id="124")
        batch = [self.target, other]
        self.assertEqual(
            self.past_attempts([], batch, job, recent_runs=[run]), [other, self.target]
        )
        for invalid in (
            dict(run, event="workflow_dispatch"),
            dict(run, head_branch="pr"),
            dict(run, conclusion="cancelled"),
        ):
            self.assertEqual(
                self.past_attempts([], batch, job, recent_runs=[invalid]), batch
            )
        for mismatch in (
            dict(job, labels=["self-hosted"]),
            dict(job, conclusion="skipped"),
            dict(job, name="patch_matrix (recovery, 1234) / download_patches"),
        ):
            self.assertEqual(
                self.past_attempts([], batch, mismatch, recent_runs=[run]), batch
            )
        self.jobs = [self.held_job()]
        self.assertEqual(
            self.past_attempts([1234, 2345], [self.target], job, recent_runs=[run]),
            [self.target],
        )

    def test_manual_review_groups_prefixes_but_keeps_evidence(self):
        targets = [
            dict(patch_id=str(i), patch_name=name)
            for i, name in enumerate(["12-RISCV-10", "12-RISCV-2", "13-RISCV-1"], 1)
        ]
        holds = [
            dict(patch_id=str(i), partial_ice_runs=[i + 10, i]) for i in range(1, 4)
        ]
        grouped = recovery.review_groups(targets, holds)
        self.assertEqual([r["patch_id"] for r in grouped["12"]], ["2", "1"])
        self.assertEqual(grouped["13"], [dict(holds[2], position=1)])
        self.assertEqual(grouped["12"][0]["partial_ice_runs"], [12, 2])

    def test_old_window_warns_only_after_a_day_without_progress(self):
        now = datetime(2026, 12, 27, 11, tzinfo=timezone.utc)
        start = datetime(2026, 12, 18, 12)
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.dict(
            os.environ, {"GITHUB_STEP_SUMMARY": "summary"}
        ), patch("sys.stdout", new_callable=StringIO) as output:
            recovery.report_progress(start, {"created_at": "2026-12-27T10:00:00Z"}, now)
            self.assertIn("8 daily windows", Path("summary").read_text())
            old = {"created_at": "2026-12-26T11:00:00Z"}
            recovery.report_progress(datetime(2026, 12, 26, 12), old, now)
            self.assertEqual(output.getvalue(), "")
            recovery.report_progress(start, old, now)
            self.assertIn("::warning::", output.getvalue())

    def test_new_missing_evidence_still_gets_retried_after_two_ice_reports(self):
        self.jobs = [self.held_job()]
        latest = self.held_job()
        latest["steps"][2]["conclusion"] = "skipped"
        self.assertEqual(
            self.past_attempts([2345, 3456, 1234], [self.target], latest), [self.target]
        )

    def test_new_failed_publication_breaks_the_ice_streak(self):
        self.jobs = [self.held_job()]
        latest = self.held_job()
        latest["steps"][0]["conclusion"] = "failure"
        self.assertEqual(
            self.past_attempts([2345, 3456, 1234], [self.target], latest), [self.target]
        )

    def test_unseen_then_oldest_retry_first_and_record_deferrals(self):
        targets = [dict(patch_id=str(i), patch_name=f"case-{i}") for i in range(1, 8)]
        attempts = {1: [10], 2: [11], 3: [12], 4: [13], 5: [9], 6: [], 7: [15, 14]}
        self.run["conclusion"] = "failure"

        def get(url):
            path = urlsplit(url).path
            if path == "actions/artifacts":
                name = parse_qs(urlsplit(url).query)["name"][0]
                pid = int(name.split("-")[1])
                return {
                    "artifacts": [
                        dict(name=name, expired=False, workflow_run={"id": r})
                        for r in attempts[pid]
                    ]
                }
            if not path.endswith("/jobs"):
                return self.run
            run = int(path.split("/")[2])
            pid = next(p for p, runs in attempts.items() if run in runs)
            job = self.held_job()
            job["name"] = job["name"].replace(", 123)", f", {pid})")
            job["steps"][2]["name"] = f"Record partial ICE for patch {pid}"
            return {"jobs": [job]}

        deferred = []
        todo = recovery.missing_targets(
            get, self.repo, "main", targets, deferred=deferred
        )
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.dict(
            os.environ, {"START": "a", "END": "b", "GITHUB_STEP_SUMMARY": "summary"}
        ):
            recovery.record_queue(todo, deferred)
            plan = json.loads(Path("recovery-plan.json").read_text())
            self.assertEqual(plan["selected"], ["6", "5", "1", "2"])
            self.assertEqual(plan["waiting"], ["3", "4"])
            self.assertEqual(
                plan["manual_review"], [{"patch_id": "7", "partial_ice_runs": [15, 14]}]
            )

    def test_held_attempts_do_not_starve_new_patches_or_hide_infrastructure_errors(
        self,
    ):
        job = self.held_job()
        self.jobs = [job]
        fresh = dict(patch_id="124", patch_name="other")
        for mapping, key, value in (
            (job["steps"][2], "conclusion", "skipped"),
            (job["steps"][2], "name", "Record partial ICE for patch 124"),
        ):
            with patch.dict(mapping, {key: value}):
                self.assertEqual(
                    self.past_attempts([1234, 2345], [self.target, fresh]),
                    [fresh, self.target],
                )
        for mapping, key, value in (
            (job, "labels", ["self-hosted"]),
            (job["steps"][0], "conclusion", "failure"),
            (job["steps"][1], "conclusion", "skipped"),
            (job["steps"][3], "conclusion", "skipped"),
            (self.run, "path", ".github/workflows/patchworks.yaml"),
            (self.run, "event", "workflow_dispatch"),
            (self.run, "conclusion", "cancelled"),
        ):
            with self.subTest(key=key, value=value), patch.dict(mapping, {key: value}):
                self.assertEqual(
                    self.past_attempts([1234, 2345], [self.target]), [self.target]
                )

    def test_source_must_be_unique_usable_and_from_this_run(self):
        now = datetime(2026, 12, 19, tzinfo=timezone.utc)
        baseline = "a" * 40
        valid = dict(
            name="gcc-sources-" + baseline,
            expired=False,
            size_in_bytes=45,
            expires_at=(now + timedelta(days=5)).isoformat(),
        )

        def get(path):
            self.assertEqual(urlsplit(path).path, "actions/runs/88/artifacts")
            self.assertEqual(parse_qs(urlsplit(path).query)["name"], [valid["name"]])
            return {"artifacts": items}

        items = [valid]
        recovery.require_source(get, 88, baseline, now)
        for items in (
            [],
            [valid, valid],
            [dict(valid, name="other")],
            [dict(valid, expired=True)],
            [dict(valid, size_in_bytes=0)],
            [dict(valid, expires_at="2026-12-19T06:00:00Z")],
        ):
            with self.subTest(items=items), self.assertRaises(ValueError):
                recovery.require_source(get, 88, baseline, now)

    def test_recovery_skips_terminal_patches_but_keeps_series_prerequisites(self):
        tools = ROOT / "riscv-gnu-toolchain/scripts"
        with patch.object(sys, "path", [str(tools), *sys.path]):
            import create_patches_files
            import riscv_patch_scope

        series = {
            "name": "RISC-V example",
            "web_url": "https://example.org/series",
            "patches": [{"id": i, "mbox": str(i)} for i in range(1, 4)],
        }

        def detail(i):
            return dict(
                project={"id": 6},
                id=int(i),
                name="RISC-V: example",
                state={"1": "committed", "2": "superseded", "3": "new"}[i],
                series=[{"id": 456}],
                web_url="https://example.org/" + i,
            )

        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.object(
            riscv_patch_scope, "patch_detail", side_effect=detail
        ), patch.object(create_patches_files, "request_page") as fetch, patch.object(
            sys, "path", sys.path.copy()
        ):
            fetch.return_value.json.return_value = series
            self.assertEqual(recovery.prepare_patches(), [])
            Path("patch_numbers_to_run.txt").write_text("1 2 3")
            targets = recovery.prepare_patches()
            self.assertEqual([t["patch_id"] for t in targets], ["3"])
            urls = Path("patch_urls") / targets[0]["patch_name"]
            self.assertEqual(urls.read_text().splitlines(), ["1", "2", "3"])

    def test_truncated_matrix_name_can_still_report_an_application_failure(self):
        self.job["name"] = (
            "patch_matrix (456-long-subject... / Record application failure 123-"
            + "a" * 40
            + "-"
            + "b" * 40
            + "-false"
        )
        self.assertEqual(self.missing(), [])
        self.job["name"] = self.job["name"].replace("123-", "1234-")
        self.assertEqual(self.missing(), [self.target])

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

    def matrix(self, targets, flag="false", attempt="1"):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {
                "GITHUB_REPOSITORY": self.repo,
                "GITHUB_REF_NAME": "main",
                "GITHUB_RUN_ATTEMPT": attempt,
                "GITHUB_OUTPUT": tmp + "/out",
                "GITHUB_STEP_SUMMARY": tmp + "/summary",
                "START": "2026-12-16T12:00:00",
                "END": "2026-12-17T12:00:00",
                "PATCHWORK_REPORTING_ENABLED": flag,
            },
        ), patch.object(sys, "argv", ["recovery.py", "matrix"]), patch.object(
            recovery, "prepare_patches", return_value=targets
        ), patch.object(
            recovery.subprocess,
            "check_output",
            side_effect=lambda cmd: json.dumps(self.get(cmd[2].split("/", 3)[3])),
        ):
            with chdir(tmp):
                recovery.main()
            lines = Path(tmp + "/out").read_text().splitlines()
            return {k: json.loads(v) for k, v in (line.split("=", 1) for line in lines)}

    def test_batches_resume_after_filtering_completed_work(self):
        targets = [
            dict(patch_id=str(i), patch_name=f"456-example-{i}")
            for i in range(123, 129)
        ]
        self.assertEqual(
            self.matrix(targets), dict(patch_list=targets[1:5], has_more=True)
        )
        self.jobs += [
            dict(self.job, name=self.job["name"].replace("123", str(i)))
            for i in range(124, 128)
        ]
        self.assertEqual(
            self.matrix(targets), dict(patch_list=targets[5:], has_more=False)
        )
        self.assertEqual(self.matrix([]), dict(patch_list=[], has_more=False))
        self.assertFalse(self.matrix(targets[:4], "true")["has_more"])

    def test_publication_and_explicit_replays_keep_their_candidates(self):
        for flag, attempt in (("true", "1"), ("TRUE", "1"), ("false", "2")):
            self.assertEqual(
                self.matrix([self.target], flag, attempt)["patch_list"], [self.target]
            )
            self.assertEqual(self.requests, [])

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
