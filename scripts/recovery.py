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
from zipfile import ZipFile

from completed_comparison import SCHEDULED_WORKFLOWS, entries
from patch_matrix import patch_targets


DOWNTIME = ".github/workflows/downtime-runner.yaml"
CHECKPOINT = "downtime_runner_success"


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
        rf" / Record scheduled result {patch_id}-[a-f0-9]{{40}}-[a-f0-9]{{40}}-false$",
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


def missing_targets(get, repo, branch, targets):
    """Shadow recovery asks if the patch was handled, independently of today's tip."""

    @cache
    def jobs(run_id):
        if not scheduled(get(f"actions/runs/{run_id}"), repo, branch):
            return []
        return list(
            entries(get, f"actions/runs/{run_id}/jobs", "jobs", filter="latest")
        )

    missing = []
    for target in targets:
        name = target["patch_name"] + "-downloaded-patches"
        patch_id = target["patch_id"]
        # The artifact is only an index into candidate runs. Neither its
        # presence nor its contents can certify a result.
        for artifact in entries(get, "actions/artifacts", "artifacts", name=name):
            if artifact["expired"] or artifact["name"] != name:
                continue
            run_id = artifact["workflow_run"]["id"]
            if any(terminal_job(job, patch_id) for job in jobs(run_id)):
                print(f"Patch {patch_id} already handled in scheduled run {run_id}")
                break
        else:
            missing.append(target)
    return missing


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    branch = os.environ["GITHUB_REF_NAME"]

    def api(path):
        return subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"])

    def get(path):
        return json.loads(api(path))

    if sys.argv[1] == "window":
        start = last_checkpoint(
            get, lambda i: api(f"actions/artifacts/{i}/zip"), repo, branch
        )
        dates = window(start, datetime.now(timezone.utc))
        if not dates:
            print("Recovery is caught up through yesterday noon UTC")
            return
        outputs = {"start_date": dates[0].isoformat(), "end_date": dates[1].isoformat()}
    elif sys.argv[1] == "matrix":
        names = Path("artifact_names.txt")
        targets = patch_targets(
            json.loads(names.read_text()) if names.exists() else [],
            Path("patchworks_metadata"),
        )
        # In publication mode the preceding Patchwork check is authoritative.
        if (
            os.environ["PATCHWORK_REPORTING_ENABLED"].lower() != "true"
            and os.environ["GITHUB_RUN_ATTEMPT"] == "1"
        ):
            targets = missing_targets(get, repo, branch, targets)
        outputs = {"patch_list": json.dumps(targets)}
    else:
        raise ValueError("Expected window or matrix")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for key, value in outputs.items():
            print(f"{key}={value}", file=output)


if __name__ == "__main__":
    main()
