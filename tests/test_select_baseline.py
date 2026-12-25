"""A production issue binds a GCC revision to just one set of raw results."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from select_baseline import select


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.repo = "riseproject-dev/gcc-postcommit-ci"
        self.sha = "7c682eb" + "0" * 33
        self.issue = dict(
            number=443,
            title="Testsuite Status " + self.sha,
            labels=[{"name": "valid-baseline"}],
            body=f"[other sums](https://github.com/{self.repo}/actions/runs/41/artifacts/3)\n"
            f"Associated run is: https://github.com/{self.repo}/actions/runs/42\r\n",
        )
        self.run = dict(
            path=".github/workflows/run-frequent.yaml",
            head_repository={"full_name": self.repo},
            event="schedule",
            head_branch="main",
            conclusion="success",
        )

    def get(self, path):
        if path.startswith("issues?"):
            return [self.issue]
        self.assertEqual(path, "actions/runs/42")
        return self.run

    def test_follow_the_issue_even_with_other_runs_for_the_same_sha(self):
        other = dict(self.issue, body=self.issue["body"].replace("/42", "/43"))
        blocked = dict(other, labels=other["labels"] + [{"name": "invalid"}])

        def get(path):
            if path.startswith("issues?"):
                if path.endswith("&page=1"):
                    return [blocked] * 100
                return [self.issue, other]
            return self.get(path)

        self.assertEqual(select(get, self.repo), (self.sha, "42"))

    def test_manual_replay_selects_the_requested_revision(self):
        def get(path):
            if path.startswith("issues?"):
                return [
                    dict(self.issue, title="Testsuite Status " + "a" * 40),
                    self.issue,
                ]
            return self.get(path)

        self.assertEqual(select(get, self.repo, "7C682EB"), (self.sha, "42"))
        with self.assertRaises(ValueError):
            select(get, self.repo, "b" * 40)

    def test_missing_foreign_or_ambiguous_run_is_rejected(self):
        body = self.issue["body"]
        for bad in [
            "",
            body * 2,
            body.replace(self.repo, "other/repo"),
            body.replace("/42", "/42/extra"),
        ]:
            with self.subTest(body=bad), patch.dict(
                self.issue, body=bad
            ), self.assertRaises(ValueError):
                select(self.get, self.repo)

    def test_untrusted_or_failed_producer_is_rejected(self):
        for field, value in [
            ("head_repository", {"full_name": "other/repo"}),
            ("head_branch", "topic"),
            ("event", "pull_request"),
            ("path", ".github/workflows/staging.yaml"),
            ("conclusion", "failure"),
            ("conclusion", None),
        ]:
            with self.subTest(field=field), patch.dict(
                self.run, {field: value}
            ), self.assertRaises(ValueError):
                select(self.get, self.repo)
