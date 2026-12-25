"""Find a reported scheduled result for the exact patch and GCC revisions."""

import itertools
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlencode


SCHEDULED_WORKFLOWS = {
    ".github/workflows/patchworks.yaml",
    ".github/workflows/downtime-runner.yaml",
}


def entries(get, endpoint, field, **query):
    for page in itertools.count(1):
        params = urlencode({**query, "per_page": 100, "page": page})
        items = get(f"{endpoint}?{params}")[field]
        yield from items
        if len(items) < 100:
            break


def completed_run(
    get, repo, ref, revision, patch, baseline, baseline_run, tip, reporting
):
    key = f"{patch}-{baseline}-{baseline_run}-{tip}-{reporting}"
    for prefix, job in (
        ("completed-comparison", "Record scheduled result"),
        ("reported-apply-failure", "Record application failure"),
    ):
        run_id = verified_run(
            get, repo, ref, revision, f"{prefix}-{key}", f" / {job} {key}"
        )
        if run_id is not None:
            return run_id
    return None


def verified_run(get, repo, ref, revision, name, suffix):
    for artifact in entries(get, "actions/artifacts", "artifacts", name=name):
        source = artifact.get("workflow_run") or {}
        if (
            artifact["expired"]
            or artifact["name"] != name
            or source.get("head_sha") != revision
        ):
            continue
        run_id = source["id"]
        run = get(f"actions/runs/{run_id}")
        if (
            run["event"] != "schedule"
            or run["path"] not in SCHEDULED_WORKFLOWS
            or run["head_branch"] != ref
            or run["head_repository"]["full_name"] != repo
        ):
            continue
        # A build has an artifact token. Require the corresponding hosted
        # job as well, including when neither GCC revision accepted the patch.
        for job in entries(get, f"actions/runs/{run_id}/jobs", "jobs", filter="latest"):
            if (
                job["name"].endswith(suffix)
                and job["labels"] == ["ubuntu-24.04"]
                and job["conclusion"] == "success"
            ):
                return run_id
    return None


def main():
    repo = os.environ["GITHUB_REPOSITORY"]

    def get(path):
        return json.loads(
            subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"])
        )

    try:
        run_id = completed_run(
            get,
            repo,
            os.environ["GITHUB_REF_NAME"],
            os.environ["GITHUB_SHA"],
            os.environ["PATCH_ID"],
            os.environ["BASELINE"],
            os.environ["BASELINE_RUN"],
            os.environ["TIP"],
            os.environ["PATCHWORK_REPORTING_ENABLED"],
        )
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError, TypeError):
        print(
            "::warning::Could not verify a previous result. This patch will be tested."
        )
        return
    if run_id is not None:
        print(
            f"Reusing the reported result in https://github.com/{repo}/actions/runs/{run_id}"
        )
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            print(f"completed_run={run_id}", file=output)


if __name__ == "__main__":
    main()
