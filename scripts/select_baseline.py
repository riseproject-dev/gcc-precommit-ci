"""Resolve the GCC commit and its producing run together, before starting builds."""

import json
import os
from pathlib import Path
import re
import sys

from prepare_test_comparison import gh_api

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "riscv-gnu-toolchain/scripts")
)
from get_baseline_hash import filter_results


def select(get, repo, requested=""):
    if requested and not re.fullmatch(r"[0-9a-fA-F]{7,40}", requested):
        raise ValueError("Invalid baseline revision")
    # A later run may build the same SHA. Follow the selected issue, never the
    # newest upload or a link from the previous side of its comparison.
    page = 1
    while True:
        issues = get(f"issues?state=all&labels=valid-baseline&per_page=100&page={page}")
        for issue in issues:
            if not filter_results(issue):
                continue
            sha = issue["title"].split()[-1]
            if not sha.startswith(requested.lower()):
                continue
            ids = re.findall(
                rf"^Associated run is: https://github\.com/{re.escape(repo)}/actions/runs/([1-9][0-9]*)[ \t\r]*$",
                issue["body"] or "",
                re.MULTILINE,
            )
            if len(ids) != 1:
                raise ValueError(
                    f"Expected one associated run on {repo}#{issue['number']}"
                )
            run = get(f"actions/runs/{ids[0]}")
            if not (
                run["head_branch"] == "main"
                and run["head_repository"]["full_name"] == repo
                and run["path"] == ".github/workflows/run-frequent.yaml"
                and run["event"] in ("schedule", "workflow_dispatch")
                and run["conclusion"] == "success"
            ):
                raise ValueError(
                    f"Run {ids[0]} is not a successful production baseline"
                )
            print(f"Baseline {sha} from {repo}#{issue['number']}, run {ids[0]}")
            return sha, ids[0]
        if len(issues) < 100:
            raise ValueError(f"No valid baseline for {requested or 'trunk'} in {repo}")
        page += 1


if __name__ == "__main__":
    repo = os.environ["POSTCOMMIT_REPOSITORY"]
    sha, run = select(
        lambda path: json.loads(gh_api([f"repos/{repo}/{path}"])),
        repo,
        os.environ["REQUESTED_BASELINE"],
    )
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"baseline_hash={sha}", file=output)
        print(f"baseline_run_id={run}", file=output)
