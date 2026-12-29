import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import publish_patchwork as pw


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.data = dict(
            state="warning",
            description="1/1 vs GCC abc: review 2 FAIL",
            target_url=f"https://github.com/{pw.REPO}/issues/1#issuecomment-5",
        )
        self.result = dict(
            self.data, id=11, user={"username": "reporter"}, context=pw.CONTEXT
        )

    def send(self, api):
        return pw.publish(123, self.data, "reporter", "example", api)

    def test_one_post_and_exact_readback(self):
        api = Mock(
            side_effect=[
                [
                    dict(self.result, context="other"),
                    dict(self.result, state="pending"),
                    dict(self.result, user={"username": "other"}),
                ],
                {"id": 11},
                [self.result],
            ]
        )
        self.assertEqual(self.send(api), "published and verified")
        get, post, verify = api.call_args_list
        self.assertEqual(get, verify)
        self.assertFalse(get.kwargs)
        self.assertEqual(post.args, ("patches/123/checks/",))
        self.assertEqual(post.kwargs["data"], dict(self.data, context=pw.CONTEXT))

    def test_existing_check_is_immutable_even_after_policy_change(self):
        for state in pw.STATES:
            api = Mock(return_value=[dict(self.result, state=state)])
            self.assertEqual(self.send(api), "already reported")
            api.assert_called_once()

    def test_ambiguous_post_is_not_repeated(self):
        api = Mock(side_effect=[[], TimeoutError(), [self.result]])
        with self.assertRaises(TimeoutError):
            self.send(api)
        self.assertEqual(self.send(api), "already reported")
        self.assertEqual(api.call_count, 3)

    def test_missing_or_conflicting_response_fails(self):
        for existing in (
            [],
            [dict(self.result, state="success")],
            [dict(self.result, id=19)],
        ):
            api = Mock(side_effect=[[], {"id": 11}, existing])
            with self.assertRaises(RuntimeError):
                self.send(api)
            self.assertEqual(api.call_count, 3)

    def test_no_post_when_read_fails_or_target_is_untrusted(self):
        api = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            self.send(api)
        self.data["target_url"] += "?unexpected"
        with self.assertRaises(ValueError):
            self.send(api)
        api.assert_called_once()

    def test_no_credentials_on_nonproduction_runs(self):
        env = dict(
            GITHUB_REPOSITORY=pw.REPO,
            GITHUB_REF="refs/heads/main",
            GITHUB_EVENT_NAME="schedule",
            GITHUB_WORKFLOW="Patchworks",
            REPORTING="final",
        )
        for key, value in dict(
            GITHUB_REPOSITORY="other/repo",
            GITHUB_REF="refs/heads/dev",
            GITHUB_EVENT_NAME="workflow_dispatch",
            GITHUB_WORKFLOW="Staging",
            REPORTING="true",
        ).items():
            with patch.dict(
                os.environ, {**env, key: value}, clear=True
            ), self.assertRaises(SystemExit):
                pw.main()

    def test_only_isolated_job_consumes_the_environment_secret(self):
        workflows = ROOT / ".github/workflows"
        workflow = (workflows / "report-series.yaml").read_text()
        setup, publish = workflow.split("\n  publish:")
        self.assertNotIn("secrets.PATCHWORK_FINAL_TOKEN", setup)
        self.assertIn("environment: patchwork-final", publish)
        self.assertIn("python3 -I scripts/publish_patchwork.py", publish)
        self.assertNotIn("issues: write", publish)
        self.assertNotIn("download-artifact", publish)
        for name in ["patchworks", "downtime-runner"]:
            call = (
                (workflows / (name + ".yaml"))
                .read_text()
                .split("\n  report-series:")[1]
            )
            self.assertIn("github.event_name == 'schedule'", call)
            self.assertNotIn("secrets: inherit", call)
        self.assertNotIn(
            "PATCHWORK_FINAL_TOKEN", (workflows / "regression-worker.yaml").read_text()
        )
