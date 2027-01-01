from contextlib import chdir
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "riscv-gnu-toolchain" / "scripts"))
import create_patches_files as patches
from manual_patch import select_patch
from patch_matrix import patch_targets


class ManualPatchTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "GITHUB_REPOSITORY": "riseproject-dev/gcc-precommit-ci",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_WORKFLOW": "Staging",
            "INCLUDE_GENERIC_PATCH": "true",
            "PATCH_ID": "154213",
        }
        self.detail = self.enterContext(patch.object(patches, "patch_detail"))
        self.page = self.enterContext(patch.object(patches, "request_page"))
        self.detail.return_value = {
            "id": 154213,
            "name": "match.pd: Fold COND_LEN_ANY_ACTIVE",
            "project": {"id": 6},
            "diff": "--- a/gcc/match.pd\n+++ b/gcc/match.pd\n@@ -1 +1 @@\n-a\n+b\n",
            "series": [{"id": 42}],
            "web_url": "patch",
        }

    def test_single_opt_in_preserves_prefix_and_automatic_scope(self):
        self.assertEqual(list(patches.selected_patches([self.detail.return_value])), [])
        self.page.return_value.json.return_value = {
            "name": "GCC",
            "web_url": "series",
            "patches": [
                {"id": 1, "mbox": "prerequisite"},
                {"id": 154213, "mbox": "requested"},
                {"id": 3, "mbox": "later"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            select_patch(self.env, patches)
            self.detail.assert_called_once_with(154213)
            names = json.loads(Path("artifact_names.txt").read_text())
            self.assertEqual(
                patch_targets(names, Path("patchworks_metadata")),
                [{"patch_name": "42-GCC-2", "patch_id": "154213"}],
            )
            self.assertEqual(
                Path("patch_urls/42-GCC-2").read_text(), "prerequisite\nrequested\n"
            )

    def test_invalid_requests_never_fetch_patches(self):
        for field, values in {
            "GITHUB_REPOSITORY": ["fork/gcc-precommit-ci"],
            "GITHUB_REF": ["refs/heads/topic"],
            "GITHUB_EVENT_NAME": ["pull_request", "schedule"],
            "GITHUB_WORKFLOW": ["Patchworks", "Downtime-Runner"],
            "INCLUDE_GENERIC_PATCH": ["", "false"],
            "PATCH_ID": ["", "0", "-1", "1 2", "1\n", "https://example.com"],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(
                    ValueError
                ):
                    select_patch({**self.env, field: value}, patches)
        self.detail.assert_not_called()

    def test_only_the_requested_gcc_diff_is_accepted(self):
        for change in ({"id": 9}, {"project": {"id": 1}}, {"diff": ""}):
            with patch.dict(self.detail.return_value, change), self.assertRaises(
                ValueError
            ):
                select_patch(self.env, patches)
        self.page.assert_not_called()

    def test_only_manual_staging_exposes_the_override(self):
        workflows = ROOT / ".github/workflows"
        staging = (workflows / "staging.yaml").read_text()
        manual = staging.split("\n  manually-triggered-workflow-dispatch:")[1]
        forward = "include_generic_patch: ${{ inputs.include_generic_patch }}"
        self.assertIn(forward, manual.split("\n  get-patch-info:")[0])
        self.assertEqual(staging.count(forward), 1)
        polling = (workflows / "patchworks.yaml").read_text()
        dispatch = polling.split("\n  workflow_dispatch:")[1].split("\npermissions:")[0]
        self.assertNotIn("include_generic_patch", dispatch)
        self.assertIn("python scripts/create_patches_files.py -patch", polling)
