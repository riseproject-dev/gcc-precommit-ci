"""Bound downtime scans and check hosted results before rebuilding old patches."""

from datetime import datetime, timedelta, timezone
from functools import cache
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import sleep
from zipfile import ZipFile

from completed_comparison import SCHEDULED_WORKFLOWS, entries
from patch_matrix import patch_targets


DOWNTIME = ".github/workflows/downtime-runner.yaml"
CHECKPOINT = "downtime_runner_success"
# Each patch can occupy a worker for 24 hours. Leave a day of the five-day
# source lifetime for setup, queueing and retries. Check actual expiry too.
MAX_PATCHES = 4


def require_source(get, run_id, baseline, now):
    """Fail before opening a patch issue if the run lost its source archive."""
    name = f"gcc-sources-{baseline}"
    matches = [
        item
        for item in entries(
            get, f"actions/runs/{run_id}/artifacts", "artifacts", name=name
        )
        if item["name"] == name and item["expired"] is False
    ]
    if len(matches) != 1 or matches[0]["size_in_bytes"] <= 0:
        raise ValueError(f"Expected one nonempty {name} in run {run_id}")
    expires = datetime.fromisoformat(matches[0]["expires_at"].replace("Z", "+00:00"))
    if expires <= now + timedelta(hours=6):
        raise ValueError(f"{name} expires too soon to start another patch")


def prepare_patches():
    """Use the pinned selector and keep prerequisites of active patches intact."""
    sys.path.insert(
        0, str(Path(__file__).resolve().parents[1] / "riscv-gnu-toolchain/scripts")
    )
    from close_old_issues import TERMINAL_STATES
    from create_patches_files import selected_patches, write_patch_files
    from riscv_patch_scope import patch_detail

    path = Path("patch_numbers_to_run.txt")
    ids = path.read_text().split() if path.exists() else []
    patches = (patch_detail(i) for i in ids)
    write_patch_files(
        selected_patches(p for p in patches if p["state"] not in TERMINAL_STATES)
    )
    return patch_targets(
        json.loads(Path("artifact_names.txt").read_text()),
        Path("patchworks_metadata"),
    )


def scheduled(run, repo, branch):
    return (
        run["event"] == "schedule"
        and run["path"] in SCHEDULED_WORKFLOWS
        and run["head_branch"] == branch
        and run["head_repository"]["full_name"] == repo
    )


def window(start, now):
    """Preserve the old cutoff at yesterday noon UTC. Catch up one day at a time."""
    cutoff = (now.astimezone(timezone.utc) - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0, tzinfo=None
    )
    if start is None:
        start = cutoff - timedelta(days=1)
    if start > now.astimezone(timezone.utc).replace(tzinfo=None):
        raise ValueError("Recovery checkpoint is in the future")
    if start >= cutoff:
        return None
    return start, min(start + timedelta(days=1), cutoff)


def last_checkpoint(get, download, repo, branch):
    # Only an empty history permits bootstrap. A failed lookup or a broken ZIP
    # must never move an existing recovery window forward.
    for artifact in entries(get, "actions/artifacts", "artifacts", name=CHECKPOINT):
        if artifact["name"] != CHECKPOINT or artifact["expired"]:
            continue
        run_id = artifact["workflow_run"]["id"]
        run = get(f"actions/runs/{run_id}")
        if not (scheduled(run, repo, branch) and run["path"] == DOWNTIME):
            continue
        if run["conclusion"] != "success":
            continue
        with ZipFile(BytesIO(download(artifact["id"]))) as archive:
            item = archive.getinfo("end_date.txt")
            if item.file_size > 64 or len(archive.infolist()) != 1:
                raise ValueError("Invalid recovery checkpoint")
            value = archive.read(item).decode("ascii").strip()
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    return None


def terminal_job(job, patch_id):
    """A hosted result is authoritative even if a sibling matrix entry failed."""
    if job["conclusion"] != "success" or job["labels"] != ["ubuntu-24.04"]:
        return False
    name = job["name"]
    if re.search(
        rf" / Record (?:scheduled result|application failure) {patch_id}-[a-f0-9]{{40}}-(?:[1-9][0-9]*-)?[a-f0-9]{{40}}-false$",
        name,
    ):
        return True
    # No tests are expected if both git am attempts failed. A skipped build
    # alone cannot establish this. Require the specific hosted reporting step.
    return name.endswith(f", {patch_id}) / apply") and any(
        step["name"] == "Report patch failed to apply anywhere"
        and step["conclusion"] == "success"
        for step in job["steps"]
    )


def held_comparison(job, patch_id):
    """Return the ICE marker for a reported hold, or None for other jobs."""
    if (
        job["labels"] != ["ubuntu-24.04"]
        or job["conclusion"] != "failure"
        or not job["name"].endswith(f", {patch_id}) / summarize / generate-issues")
    ):
        return None
    steps = {step["name"]: step["conclusion"] for step in job["steps"]}
    if (
        steps.get("Update test report comment") == "success"
        and steps.get("Publish testsuite verdict") == "success"
        and steps.get("Keep incomplete comparisons in the recovery window") == "failure"
    ):
        return steps.get(f"Record partial ICE for patch {patch_id}") == "success"
    return None


def defer_patch(repo, patch_id, runs):
    links = " ".join(
        f"https://github.com/{repo}/actions/runs/{run_id}" for run_id in runs
    )
    message = (
        f"Patchwork {patch_id} needs manual review. Two recovery runs reported "
        f"compiler crashes with incomplete coverage. Retry with Patchworks. {links}"
    )
    print(f"::warning::{message}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as output:
            print(f"- {message}", file=output)


def missing_targets(get, repo, branch, targets, *, deferred=None):
    """Shadow recovery asks if the patch was handled, independently of today's tip."""

    @cache
    def jobs(run_id):
        run = get(f"actions/runs/{run_id}")
        if not scheduled(run, repo, branch):
            return False, []
        return run["path"] == DOWNTIME and run["conclusion"] == "failure", list(
            entries(get, f"actions/runs/{run_id}/jobs", "jobs", filter="latest")
        )

    missing = []
    retries = []
    for target in targets:
        name = target["patch_name"] + "-downloaded-patches"
        patch_id = target["patch_id"]
        attempts = {}
        # The artifact is only an index into candidate runs. Neither its
        # presence nor its contents can certify a result.
        for artifact in entries(get, "actions/artifacts", "artifacts", name=name):
            if artifact["expired"] or artifact["name"] != name:
                continue
            run_id = artifact["workflow_run"]["id"]
            failed_recovery, history = jobs(run_id)
            if any(terminal_job(job, patch_id) for job in history):
                print(f"Patch {patch_id} already handled in scheduled run {run_id}")
                break
            if failed_recovery:
                for job in history:
                    marker = held_comparison(job, patch_id)
                    if marker is not None:
                        attempts[run_id] = marker
                        break
                    # A failed attempt may stop before publishing a verdict.
                    # It must not disappear behind two older ICE reports.
                    if (
                        job["labels"] == ["ubuntu-24.04"]
                        and job["conclusion"] != "skipped"
                        and job["name"].endswith(
                            (
                                f", {patch_id}) / apply",
                                f", {patch_id}) / summarize / generate-issues",
                            )
                        )
                    ):
                        attempts[run_id] = False
        else:
            # Require the two latest reported holds to agree. A new missing
            # baseline must still be retried even after older compiler crashes.
            recent = sorted(attempts, reverse=True)[:2]
            if len(recent) == 2 and all(attempts[r] for r in recent):
                defer_patch(repo, patch_id, recent)
                if deferred is not None:
                    deferred.append({"patch_id": patch_id, "partial_ice_runs": recent})
            elif attempts:
                retries.append((recent[0], target))
            else:
                missing.append(target)
    # Rotate the retry queue even if a whole batch repeatedly fails.
    return missing + [target for _, target in sorted(retries, key=lambda row: row[0])]


def record_queue(targets, deferred):
    ids = [t["patch_id"] for t in targets]
    plan = {
        "start": os.environ["START"],
        "end": os.environ["END"],
        "selected": ids[:MAX_PATCHES],
        "waiting": ids[MAX_PATCHES:],
        "manual_review": deferred,
    }
    Path("recovery-plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"\n### Recovery {plan['start']} to {plan['end']} UTC\n", file=summary)
        print(
            f"Selected {len(plan['selected'])} · Waiting {len(plan['waiting'])} · "
            f"Manual review {len(deferred)}",
            file=summary,
        )


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    branch = os.environ["GITHUB_REF_NAME"]

    def api(path):
        return subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"])

    def get(path):
        return json.loads(api(path))

    if sys.argv[1] == "source":
        for attempt in range(3):
            try:
                require_source(
                    get,
                    int(os.environ["GITHUB_RUN_ID"]),
                    os.environ["BASELINE"],
                    datetime.now(timezone.utc),
                )
                return
            except (subprocess.CalledProcessError, ValueError):
                if attempt == 2:
                    raise
                sleep(10)
    elif sys.argv[1] == "window":
        start = last_checkpoint(
            get, lambda i: api(f"actions/artifacts/{i}/zip"), repo, branch
        )
        dates = window(start, datetime.now(timezone.utc))
        if not dates:
            print("Recovery is caught up through yesterday noon UTC")
            return
        outputs = {"start_date": dates[0].isoformat(), "end_date": dates[1].isoformat()}
    elif sys.argv[1] == "matrix":
        targets = prepare_patches()
        # In publication mode the preceding Patchwork check is authoritative.
        if (
            os.environ["PATCHWORK_REPORTING_ENABLED"].lower() != "true"
            and os.environ["GITHUB_RUN_ATTEMPT"] == "1"
        ):
            deferred = []
            targets = missing_targets(get, repo, branch, targets, deferred=deferred)
            record_queue(targets, deferred)
        # Revisit a partial window with fresh sources. The normal hosted
        # receipts (or Patchwork checks) remove completed work on the next scan.
        outputs = {
            "patch_list": json.dumps(targets[:MAX_PATCHES]),
            "has_more": "true" if len(targets) > MAX_PATCHES else "false",
        }
    else:
        raise ValueError("Expected source, window or matrix")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for key, value in outputs.items():
            print(f"{key}={value}", file=output)


if __name__ == "__main__":
    main()
