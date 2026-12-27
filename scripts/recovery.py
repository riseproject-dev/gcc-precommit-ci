"""Bound downtime scans and check hosted results before rebuilding old patches."""

from datetime import datetime, timedelta, timezone
from functools import cache
from io import BytesIO
import json
from math import ceil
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


def recovery_cutoff(now):
    return (now.astimezone(timezone.utc) - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0, tzinfo=None
    )


def window(start, now):
    """Preserve the old cutoff at yesterday noon UTC. Catch up one day at a time."""
    cutoff = recovery_cutoff(now)
    if start is None:
        start = cutoff - timedelta(days=1)
    if start > now.astimezone(timezone.utc).replace(tzinfo=None):
        raise ValueError("Recovery checkpoint is in the future")
    if start >= cutoff:
        return None
    return start, min(start + timedelta(days=1), cutoff)


def report_progress(start, artifact, now):
    """An old window can be moving. Measure time since the last actual advance."""
    cutoff = recovery_cutoff(now)
    backlog = max(timedelta(), cutoff - start)
    days = ceil(backlog / timedelta(days=1))
    written = datetime.fromisoformat(artifact["created_at"].replace("Z", "+00:00"))
    age = int((now - written).total_seconds() // 3600)
    message = (
        f"Checkpoint {start.isoformat()} UTC · {days} daily windows to scan "
        f"through {cutoff.isoformat()} UTC · updated {age}h ago"
    )
    if days and age >= 24:
        print(f"::warning::No recovery checkpoint in 24 hours. {message}")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(message, file=summary)


def last_checkpoint(get, download, repo, branch, *, now=None):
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
        start = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
        if now is not None:
            report_progress(start, artifact, now)
        return start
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


def recent_failures(get):
    # Limit extra lookups to eight failed batches, even after a prolonged outage.
    return get(
        "actions/workflows/downtime-runner.yaml/runs?"
        "event=schedule&status=failure&per_page=8"
    )["workflow_runs"]


def missing_targets(get, repo, branch, targets, *, deferred=None, recent_runs=()):
    """Shadow recovery asks if the patch was handled, independently of today's tip."""

    runs = {r["id"]: r for r in recent_runs}

    @cache
    def jobs(run_id):
        run = runs.get(run_id) or get(f"actions/runs/{run_id}")
        if not scheduled(run, repo, branch):
            return False, []
        return run["path"] == DOWNTIME and run["conclusion"] == "failure", list(
            entries(get, f"actions/runs/{run_id}/jobs", "jobs", filter="latest")
        )

    # A failure before upload has no downloaded-patches artifact. Use the
    # hosted job only to order retries. It can never certify a result.
    early = {}
    for run_id in runs:
        failed, history = jobs(run_id)
        if not failed:
            continue
        for job in history:
            if job["labels"] != ["ubuntu-24.04"] or job["conclusion"] != "failure":
                continue
            match = re.fullmatch(
                r"patch_matrix \(recovery, ([1-9][0-9]*)\) / "
                r"(?:previous-comparison|download_patches|create-issue)",
                job["name"],
            )
            if match:
                early[match[1]] = max(early.get(match[1], 0), run_id)

    missing = []
    retries = []
    for target in targets:
        name = target["patch_name"] + "-downloaded-patches"
        patch_id = target["patch_id"]
        attempts = {early[patch_id]: False} if patch_id in early else {}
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
                if deferred is not None:
                    deferred.append({"patch_id": patch_id, "partial_ice_runs": recent})
            elif attempts:
                retries.append((recent[0], target))
            else:
                missing.append(target)
    # Rotate the retry queue even if a whole batch repeatedly fails.
    return missing + [target for _, target in sorted(retries, key=lambda row: row[0])]


def review_groups(targets, deferred):
    """Keep each prefix and its evidence. Grouping never infers a common cause."""
    names = {t["patch_id"]: t["patch_name"] for t in targets}
    groups = {}
    for item in deferred:
        patch = item["patch_id"]
        series, _, position = names[patch].split("-")
        groups.setdefault(series, []).append({"position": int(position), **item})
    for group in groups.values():
        group.sort(key=lambda item: item["position"])
    return groups


def record_queue(targets, deferred, *, groups=None):
    ids = [t["patch_id"] for t in targets]
    plan = {
        "start": os.environ["START"],
        "end": os.environ["END"],
        "selected": ids[:MAX_PATCHES],
        "waiting": ids[MAX_PATCHES:],
        "manual_review": deferred,
        "review_by_series": groups or {},
    }
    Path("recovery-plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"\n### Recovery {plan['start']} to {plan['end']} UTC\n", file=summary)
        print(
            f"Selected {len(plan['selected'])} · Waiting {len(plan['waiting'])} · "
            f"Manual review {len(deferred)}",
            file=summary,
        )
        for series, items in plan["review_by_series"].items():
            note = f"Series {series} needs review after repeated compiler crashes with incomplete coverage"
            print(f"::warning::{note} ({len(items)} patches)")
            print(f"\n#### {note}\n", file=summary)
            for item in items:
                links = " · ".join(
                    f"[run {r}](https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{r})"
                    for r in item["partial_ice_runs"]
                )
                print(
                    f"- Prefix 1–{item['position']} · patch {item['patch_id']} · {links}",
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
        now = datetime.now(timezone.utc)
        start = last_checkpoint(
            get, lambda i: api(f"actions/artifacts/{i}/zip"), repo, branch, now=now
        )
        dates = window(start, now)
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
            candidates = targets
            targets = missing_targets(
                get,
                repo,
                branch,
                candidates,
                deferred=deferred,
                recent_runs=recent_failures(get) if candidates else (),
            )
            record_queue(targets, deferred, groups=review_groups(candidates, deferred))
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
