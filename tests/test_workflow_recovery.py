"""Exercise recovery workflow shell steps and their GitHub job conditions."""

import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from collect_testsuite_report import collect
from patch_matrix import patch_targets


WORKFLOWS = ROOT / ".github/workflows"
DOWNLOAD_ACTION = (
    ROOT / ".github/actions/common/download-comparison-artifacts/action.yaml"
)


def step_blocks(path):
    """Read named step blocks without depending on a YAML package on runners."""
    text = path.read_text()
    starts = list(re.finditer(r"^( +)- name: (.+)$", text, re.MULTILINE))
    for match in starts:
        indent = len(match[1])
        lines = text[match.end() :].splitlines()[1:]
        block = []
        for line in lines:
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            block.append(line)
        yield match[2], "\n".join(block)


def named_step(path, name):
    return dict(step_blocks(path))[name]


def shell_body(block):
    lines = block.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "run: |")
    indent = len(lines[start]) - len(lines[start].lstrip())
    body = []
    for line in lines[start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return textwrap.dedent("\n".join(body))


def condition(block):
    return re.search(r"if: (\$\{\{.+\}\})", block)[1]


def evaluate(expression, values, workspace=None, cancelled=False):
    """Evaluate the small expression subset used by the recovery conditions."""
    expression = expression.removeprefix("${{").removesuffix("}}")
    for name, value in sorted(values.items(), key=lambda item: -len(item[0])):
        expression = expression.replace(name, repr(value))
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = re.sub(r"!(?!=)", "not ", expression)

    def hash_files(pattern):
        path = workspace / pattern
        return "file-hash" if path.is_file() else ""

    return eval(
        expression.strip(),
        {"__builtins__": {}},
        {
            "cancelled": lambda: cancelled,
            "contains": lambda value, member: member in value,
            "format": lambda template, *args: template.format(*args),
            "hashFiles": hash_files,
        },
    )


class WorkflowRecoveryTests(unittest.TestCase):
    def test_git_am_uses_exit_status_and_aborts_only_a_real_rejection(self):
        path = WORKFLOWS / "run-checks.yaml"
        git = """
            git() {
              case "$1 $2" in
                "am --show-current-patch=diff") return "$HAS_NO_PATCH" ;;
                "am --abort") return 0 ;;
                "am "*) echo "whitespace warning" >&2; return "$AM_STATUS" ;;
                *) return 0 ;;
              esac
            }
        """
        for step, key in (
            ("Apply patches to baseline", "apply_baseline"),
            ("Apply patches to tip of tree", "apply_tot"),
        ):
            block = named_step(path, step)
            self.assertNotIn("continue-on-error", block)
            command = re.sub(r"\$\{\{[^}]+\}\}", "abc", shell_body(block))
            for status, no_patch, output in (
                (0, 1, "true"),
                (1, 0, "false"),
                (128, 1, None),
            ):
                with self.subTest(
                    step=step, status=status
                ), tempfile.TemporaryDirectory() as tmp:
                    (Path(tmp) / "gcc").mkdir()
                    result = Path(tmp) / "result"
                    proc = subprocess.run(
                        ["bash", "-e", "-c", textwrap.dedent(git) + command],
                        cwd=tmp,
                        capture_output=True,
                        text=True,
                        env=dict(
                            os.environ,
                            GITHUB_OUTPUT=str(result),
                            AM_STATUS=str(status),
                            HAS_NO_PATCH=str(no_patch),
                        ),
                    )
                    if output is None:
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertFalse(result.exists())
                    else:
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        self.assertEqual(result.read_text().strip(), f"{key}={output}")

    def test_only_reported_double_rejections_get_an_application_receipt(self):
        body = (
            (WORKFLOWS / "run-checks.yaml")
            .read_text()
            .split("\n  record-apply-failure:\n")[1]
            .split("\n  record-result:\n")[0]
        )
        self.assertIn("needs: [lint, apply]", body)
        self.assertIn("name: reported-apply-failure-", body)
        expr = " ".join(body.split("if: >-", 1)[1].split("runs-on:", 1)[0].split())
        args = {
            "success()": True,
            "github.event_name": "schedule",
            "github.workflow": "Patchworks",
            "needs.apply.outputs.apply_failure": "true",
        }
        self.assertTrue(evaluate(expr, args))
        for key, value in (
            ("success()", False),
            ("github.event_name", "workflow_dispatch"),
            ("github.workflow", "Staging"),
            ("needs.apply.outputs.apply_failure", "false"),
        ):
            self.assertFalse(evaluate(expr, {**args, key: value}))

    def test_replays_skip_only_the_scheduled_lookup_step(self):
        path = WORKFLOWS / "run-checks.yaml"
        previous, rest = path.read_text().split("\n  download_patches:\n", 1)
        previous = previous.split("\n  previous-comparison:\n", 1)[1]
        self.assertNotIn("if:", previous.split("steps:", 1)[0])
        lookup = condition(named_step(path, "Look up a completed scheduled comparison"))
        for event, workflow, attempt, expected in (
            ("schedule", "Patchworks", 1, True),
            ("schedule", "Patchworks", 2, False),
            ("workflow_dispatch", "Patchworks", 1, False),
            ("pull_request", "Staging", 1, False),
            ("schedule", "Staging", 1, False),
        ):
            values = {
                "github.event_name": event,
                "github.workflow": workflow,
                "github.run_attempt": attempt,
            }
            with self.subTest(**values):
                self.assertEqual(evaluate(lookup, values), expected)
        download = condition(rest.split("\n  create-issue:", 1)[0])
        for previous_result, run, expected in (
            ("success", "", True),
            ("success", "123", False),
            ("failure", "", False),
        ):
            values = {
                "needs.previous-comparison.result": previous_result,
                "needs.previous-comparison.outputs.completed_run": run,
            }
            self.assertEqual(evaluate(download, values), expected)

    def test_staging_link_requires_both_issues(self):
        job = (
            (WORKFLOWS / "run-checks.yaml")
            .read_text()
            .split("\n  link-staging-issue:\n", 1)[1]
        )
        values = {
            "inputs.original_patch_issue_num": "10",
            "needs.create-issue.result": "success",
            "needs.create-issue.outputs.issue_num": "20",
        }
        self.assertTrue(evaluate(condition(job), values))
        self.assertFalse(evaluate(condition(job), values, cancelled=True))
        for field in values:
            with self.subTest(field=field):
                self.assertFalse(evaluate(condition(job), {**values, field: ""}))

    def test_lint_distinguishes_style_findings_from_checker_errors(self):
        command = shell_body(named_step(WORKFLOWS / "lint.yaml", "Lint patch"))
        header = "=== ERROR type #1: trailing whitespace (1 error(s)) ==="
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "riscv-gnu-toolchain"
            patches = work / "patches"
            patches.mkdir(parents=True)
            checker = root / "gcc-lint-tools/contrib/check_GNU_style.py"
            checker.parent.mkdir(parents=True)
            output = root / "output"
            patch = patches / "0010-patch.patch"
            for case, code, expected in (
                ("missing", "", None),
                ("empty", "", None),
                ("clean", "", "false"),
                ("findings", f"print({header!r})\nsys.exit(1)", "true"),
                ("legacy findings", f"print({header!r})", "true"),
                ("no diagnostics", "sys.exit(1)", None),
                ("bad input", "raise ValueError('malformed patch')", None),
                ("partial report", f"print({header!r})\nraise ValueError()", None),
                ("other failure", f"print({header!r})\nsys.exit(2)", None),
            ):
                with self.subTest(case=case):
                    if case != "missing":
                        (patches / "0009-patch.patch").write_text("earlier")
                        patch.write_text("" if case == "empty" else "last")
                    checker.write_text(
                        "import sys\nassert sys.argv[1] == 'patches/0010-patch.patch'\n"
                        + code
                    )
                    output.write_text("")
                    result = subprocess.run(
                        ["bash", "-e", "-c", command],
                        cwd=work,
                        env={**os.environ, "GITHUB_OUTPUT": str(output)},
                        capture_output=True,
                        text=True,
                    )
                    if expected is None:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(output.read_text(), "")
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(
                            output.read_text(), f"lint_failed={expected}\n"
                        )

    def test_lint_replaces_only_pending_comments_and_finishes_started_checks(self):
        path = WORKFLOWS / "lint.yaml"
        fallback = named_step(path, "Replace pending comment on lint error")
        self.assertIn("comment-id: ${{ inputs.lint_comment_id }}", fallback)
        self.assertIn("edit-mode: replace", fallback)
        final = named_step(path, "Report final lint status")
        values = {
            "github.workflow": "Patchworks",
            "steps.lint-start.outcome": "success",
        }
        self.assertTrue(evaluate(condition(final), values))
        self.assertFalse(evaluate(condition(final), values, cancelled=True))
        for key, value in (
            ("github.workflow", "Staging"),
            ("steps.lint-start.outcome", "skipped"),
        ):
            self.assertFalse(evaluate(condition(final), {**values, key: value}))

        with tempfile.TemporaryDirectory() as directory:
            reporter = Path(directory) / "scripts/post_check_to_patchworks.py"
            reporter.parent.mkdir()
            reporter.write_text(
                "import sys\nprint(sys.argv[sys.argv.index('-state') + 1])\n"
            )
            for passed, warned, state in (
                ("success", "skipped", "success"),
                ("skipped", "success", "warning"),
                ("skipped", "skipped", "fail"),
                ("skipped", "failure", "fail"),
            ):
                with self.subTest(state=state):
                    # A later step can fail after the result was published.
                    outcomes = {
                        "failure()": True,
                        "steps.lint-pass.outcome": passed,
                        "steps.lint-fail.outcome": warned,
                    }
                    self.assertEqual(
                        evaluate(condition(fallback), outcomes), state == "fail"
                    )
                    result = subprocess.check_output(
                        ["bash", "-e", "-c", shell_body(final)],
                        cwd=directory,
                        env={
                            **os.environ,
                            "PASS_COMMENT": passed,
                            "WARNING_COMMENT": warned,
                        },
                        text=True,
                    )
                    self.assertEqual(result.strip(), state)

    def test_reporting_can_be_bound_to_a_reviewed_dispatch(self):
        sha = "1" * 40
        modes = (
            (sha, "Patchworks", "workflow_dispatch", sha, "true"),
            (sha, "Patchworks", "workflow_dispatch", "2" * 40, "false"),
            (sha, "Patchworks", "schedule", sha, "false"),
            (sha, "Staging", "workflow_dispatch", sha, "false"),
            ("true", "Patchworks", "schedule", sha, "true"),
            ("false", "Patchworks", "workflow_dispatch", sha, "false"),
        )
        for name in (
            "run-checks",
            "lint",
            "test-regression",
            "generate-precommit-summary",
        ):
            workflow = (WORKFLOWS / (name + ".yaml")).read_text()
            match = re.search(
                r"  PATCHWORK_REPORTING_ENABLED: >-\n((?:    .+\n)+)", workflow
            )
            self.assertIsNotNone(match)
            expr = " ".join(match[1].split())
            for mode, source, event, commit, expected in modes:
                with self.subTest(workflow=name, event=event, mode=mode):
                    result = evaluate(
                        expr,
                        {
                            "vars.PATCHWORK_REPORTING_ENABLED": mode,
                            "github.workflow": source,
                            "github.event_name": event,
                            "github.sha": commit,
                        },
                    )
                    self.assertEqual(result, expected)

    def test_pilot_only_publishes_the_selected_complete_comparison(self):
        step = named_step(
            WORKFLOWS / "generate-precommit-summary.yaml", "Publish testsuite verdict"
        )
        expr = " ".join(
            step.split("PATCHWORK_REPORTING_ENABLED: >-")[1].split("STATE:")[0].split()
        )
        sha = "a" * 40
        base = {
            "env.PATCHWORK_REPORTING_ENABLED": "false",
            "github.workflow": "Patchworks",
            "github.event_name": "workflow_dispatch",
            "github.event.inputs.patch_id": "123",
            "github.run_attempt": 1,
            "vars.PATCHWORK_TEST_PILOT": sha + ":123",
            "github.sha": sha,
            "inputs.patch_id": "123",
            "steps.verdict.outputs.labels": "new-regressions",
        }
        self.assertEqual(evaluate(expr, base), "true")
        for field, value in (
            ("github.workflow", "Staging"),
            ("github.event_name", "schedule"),
            ("github.run_attempt", 2),
            ("github.sha", "b" * 40),
            ("github.event.inputs.patch_id", ""),
            ("inputs.patch_id", "124"),
            ("vars.PATCHWORK_TEST_PILOT", sha + ":124"),
            ("vars.PATCHWORK_TEST_PILOT", ""),
            ("steps.verdict.outputs.labels", "new-regressions,invalid"),
        ):
            with self.subTest(field=field, value=value):
                self.assertEqual(evaluate(expr, {**base, field: value}), "false")
        production = {
            **base,
            "env.PATCHWORK_REPORTING_ENABLED": "true",
            "github.event_name": "schedule",
            "vars.PATCHWORK_TEST_PILOT": "",
        }
        self.assertEqual(evaluate(expr, production), "true")

    def test_summary_requires_original_run_context(self):
        text = (WORKFLOWS / "generate-precommit-summary.yaml").read_text()
        trigger = text.split("\non:\n", 1)[1].split("\nenv:\n", 1)[0]
        self.assertEqual(
            re.findall(r"^  ([a-z_]+):$", trigger, re.MULTILINE),
            ["workflow_call"],
        )
        caller = (
            (WORKFLOWS / "run-checks.yaml")
            .read_text()
            .split("\n  summarize:\n", 1)[1]
            .split("\n  link-staging-issue:\n", 1)[0]
        )
        for name in ("issue_num", "build_comment_id", "test_comment_id"):
            with self.subTest(input=name):
                self.assertRegex(
                    trigger,
                    rf"(?m)^      {name}:\n        required: true\n        type: string$",
                )
                self.assertRegex(
                    caller,
                    rf"(?m)^      {name}: "
                    + re.escape("${{ needs.")
                    + r".+\.outputs\..+ "
                    + re.escape("}}")
                    + "$",
                )
        self.assertIn("patch_id: ${{ inputs.patch_id }}", caller)
        self.assertIn(' -pid "$PATCH_ID"', text)
        self.assertNotIn("debug-url.md", text)

    def test_manual_override_consumes_extracted_metadata(self):
        path = WORKFLOWS / "call-patchworks-api.yaml"
        download = shell_body(named_step(path, "Download patch"))
        patch_id = shell_body(named_step(path, "Get patch id"))
        self.assertNotIn("Extract patch", dict(step_blocks(path)))
        # The shared downloader extracts the archive into -outdir; it does not
        # leave the downloaded ZIP behind. Model that contract without HTTP.
        stub = """
            python() {
              while [ "$1" != '-outdir' ]; do shift; done
              mkdir -p "$2"
              printf 'Applied patches: 1 -> 1\\n12345\\n' > "$2/fixture-patch"
            }
        """
        script = textwrap.dedent(stub) + download + "\n" + patch_id
        script = re.sub(
            r"\$\{\{\s*steps.patch-name.outputs.patch_name\s*\}\}",
            "fixture-patch",
            script,
        )
        script = script.replace("${{ secrets.GITHUB_TOKEN }}", "fixture-token")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            env = dict(os.environ, GITHUB_OUTPUT=str(output))
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                cwd=directory,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("patch_id=12345", output.read_text())

    def test_final_patchwork_state_comes_from_published_verdict(self):
        workflow = WORKFLOWS / "generate-precommit-summary.yaml"
        block = named_step(workflow, "Publish testsuite verdict")
        self.assertIn("STATE: ${{ steps.verdict.outputs.state }}", block)
        self.assertIn('-state "$STATE"', block)
        expr = condition(block)
        values = {
            "github.workflow": "Patchworks",
            "steps.test-report.outcome": "success",
            "steps.verdict.outcome": "success",
        }
        self.assertTrue(evaluate(expr, values))
        for key, value in (
            ("github.workflow", "Staging"),
            ("steps.test-report.outcome", "failure"),
            ("steps.verdict.outcome", "skipped"),
        ):
            self.assertFalse(evaluate(expr, {**values, key: value}))

    def test_summary_uses_comparison_job_artifact_ids(self):
        workflow = WORKFLOWS / "generate-precommit-summary.yaml"
        for name, key in (
            ("Download summaries artifact", "summaries"),
            ("Download current logs artifact", "current_logs"),
            ("Download verified comparison", "evidence"),
        ):
            output = f"needs.compare-artifacts.outputs.{key}_artifact_id"
            block = named_step(workflow, name)
            self.assertIn("artifact-ids: ${{ " + output + " }}", block)
            self.assertIn(f"if: {output} != ''", block)
            self.assertIn("merge-multiple: true", block)

    def test_empty_patch_selection_skips_build_setup(self):
        for workflow in ("patchworks.yaml", "downtime-runner.yaml"):
            with self.subTest(workflow=workflow):
                text = (WORKFLOWS / workflow).read_text()
                setup = text.split("\n  init-submodules:\n", 1)[1]
                expression = condition(setup)
                output = "needs.fetch_patches.outputs.patch_targets"
                self.assertFalse(evaluate(expression, {output: "[]"}))
                self.assertTrue(evaluate(expression, {output: '["one-patch"]'}))
                matrix = text.split("\n  patch_matrix:\n", 1)[1]
                self.assertIn("init-submodules", re.search(r"needs: (.+)", matrix)[1])

    def test_only_selected_run_reports_enter_comparison(self):
        name = "gcc-linux-rv64gcv-lp64d-" + "a" * 40 + "-multilib-report.log"
        step = named_step(DOWNLOAD_ACTION, "Collect the expected report from this run")
        self.assertIn("actions/runs/$GITHUB_RUN_ID/artifacts", step)
        self.assertIn("failed_testsuite.txt", step)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            archive = workspace / "report.zip"
            output = workspace / "current_logs"
            output.mkdir()
            text = b"\t\t=== gcc: Unexpected fails for rv64gcv lp64d medlow  ===\n\nSummary\n"
            with ZipFile(archive, "w") as zipped:
                zipped.writestr(name, text)
                zipped.writestr("extra.log", "Unrelated file")
            collect(archive, name, output)
            self.assertEqual([p.name for p in output.iterdir()], [name])
            self.assertEqual((output / name).read_bytes(), text)
            with ZipFile(archive, "w") as zipped:
                zipped.writestr(name, b"incomplete without the summary separator")
            with self.assertRaises(ValueError):
                collect(archive, name, output)
            self.assertFalse((output / name).with_suffix(".partial").exists())

    def test_discovery_preserves_patch_ids_for_reporting(self):
        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory)
            name = "69792-v2_RISCV_changes-1"
            path = metadata / name
            path.write_text("Patch and series metadata\n149346")
            self.assertEqual(patch_targets([], metadata), [])
            self.assertEqual(
                patch_targets([name], metadata),
                [{"patch_name": name, "patch_id": "149346"}],
            )
            path.write_text("Patch and series metadata\ninvalid")
            with self.assertRaises(ValueError):
                patch_targets([name], metadata)

    def test_publishing_errors_are_not_ignored(self):
        paths = list(WORKFLOWS.glob("*.yaml")) + list(
            (ROOT / ".github/actions").rglob("action.yaml")
        )
        publishing_files = set()
        for path in paths:
            for name, block in step_blocks(path):
                if "scripts/post_check_to_patchworks.py" not in block:
                    continue
                publishing_files.add(path.relative_to(ROOT).as_posix())
                with self.subTest(path=path.name, step=name):
                    self.assertNotIn("continue-on-error: true", block)
        self.assertEqual(
            publishing_files,
            {
                ".github/actions/report-build-complete-status/action.yaml",
                ".github/workflows/call-patchworks-api.yaml",
                ".github/workflows/generate-precommit-summary.yaml",
                ".github/workflows/lint.yaml",
                ".github/workflows/run-checks.yaml",
                ".github/workflows/test-regression.yaml",
            },
        )

    def test_nightly_recovery_serializes_windows_and_admits_one_patch_at_a_time(self):
        text = (WORKFLOWS / "downtime-runner.yaml").read_text()
        top, jobs = text.split("\njobs:\n", 1)
        self.assertIn("group: precommit-downtime-recovery", top)
        self.assertIn("cancel-in-progress: false", top)
        self.assertIn("max-parallel: 1", jobs.split("\n  patch_matrix:\n", 1)[1])
        live = (WORKFLOWS / "patchworks.yaml").read_text()
        self.assertNotIn("precommit-downtime-recovery", live)

    def test_recovery_checkpoint_advances_only_completed_windows(self):
        text = (WORKFLOWS / "downtime-runner.yaml").read_text()
        block = text.split("\n  checkpoint:\n", 1)[1]
        expression = condition(block)
        base = {
            "needs.check_last_runner.result": "success",
            "needs.fetch_patches.result": "success",
            "needs.fetch_patches.outputs.patch_targets": "['fixture']",
            "needs.fetch_patches.outputs.has_more": "false",
            "needs.init-submodules.result": "success",
            "needs.patch_matrix.result": "success",
            "needs.report-series.result": "success",
        }
        self.assertTrue(evaluate(expression, base))
        empty = dict(base)
        empty.update(
            {
                "needs.fetch_patches.outputs.patch_targets": "[]",
                "needs.init-submodules.result": "skipped",
                "needs.patch_matrix.result": "skipped",
                "needs.report-series.result": "skipped",
            }
        )
        self.assertTrue(evaluate(expression, empty))
        for flag in ("true", ""):
            partial = {**base, "needs.fetch_patches.outputs.has_more": flag}
            self.assertFalse(evaluate(expression, partial))
        for job in (
            "check_last_runner",
            "fetch_patches",
            "init-submodules",
            "patch_matrix",
            "report-series",
        ):
            for result in ("failure", "cancelled", "skipped"):
                with self.subTest(job=job, result=result):
                    failed = dict(base, **{f"needs.{job}.result": result})
                    self.assertFalse(evaluate(expression, failed))
        self.assertFalse(evaluate(expression, base, cancelled=True))

    def test_ice_marker_is_only_written_after_scheduled_shadow_reporting(self):
        block = named_step(
            WORKFLOWS / "generate-precommit-summary.yaml",
            "Record partial ICE for patch ${{ inputs.patch_id }}",
        )
        expression = re.search(r"\$\{\{.*?\}\}", block, re.DOTALL)[0]
        expression = " ".join(expression.split())
        valid = {
            "success()": True,
            "github.workflow": "Downtime-Runner",
            "github.event_name": "schedule",
            "github.run_attempt": 1,
            "env.PATCHWORK_REPORTING_ENABLED": "false",
            "steps.publish.outcome": "success",
            "steps.verdict.outputs.partial_ice": "true",
        }
        self.assertTrue(evaluate(expression, valid))
        for field, value in (
            ("success()", False),
            ("github.workflow", "Patchworks"),
            ("github.event_name", "workflow_dispatch"),
            ("github.run_attempt", 2),
            ("env.PATCHWORK_REPORTING_ENABLED", "true"),
            ("steps.publish.outcome", "skipped"),
            ("steps.verdict.outputs.partial_ice", "false"),
        ):
            with self.subTest(field=field):
                self.assertFalse(evaluate(expression, {**valid, field: value}))

    def test_incomplete_comparisons_hold_recovery_without_hiding_new_failures(self):
        step = named_step(
            WORKFLOWS / "generate-precommit-summary.yaml",
            "Keep incomplete comparisons in the recovery window",
        )
        self.assertIn("exit 1", shell_body(step))
        for workflow, labels, expected in (
            ("Downtime-Runner", "invalid,new-regressions", True),
            ("Downtime-Runner", "new-regressions", False),
            ("Patchworks", "invalid", False),
        ):
            values = {
                "github.workflow": workflow,
                "steps.verdict.outputs.labels": labels,
            }
            self.assertEqual(evaluate(condition(step), values), expected)


if __name__ == "__main__":
    unittest.main()
