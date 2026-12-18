"""Resume scheduled Patchwork polling after the last successful discovery."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlencode


def poll_start(get, current):
    """A workflow may still be compiling long after its fetch job succeeded."""
    end = datetime.fromisoformat(current["created_at"])
    # Older windows are handled by Downtime-Runner through yesterday noon UTC.
    floor = (end - timedelta(days=1)).replace(hour=12, minute=0, second=0)
    params = urlencode(
        {
            "branch": current["head_branch"],
            "event": "schedule",
            "created": f"<={current['created_at']}",
            "per_page": 100,
        }
    )
    path = f"actions/workflows/{current['workflow_id']}/runs?{params}"
    earliest = end
    for page in range(1, 11):
        runs = get(f"{path}&page={page}")["workflow_runs"]
        for run in runs:
            if run["id"] >= current["id"]:
                continue
            start = datetime.fromisoformat(run["created_at"])
            if start <= floor:
                return floor
            earliest = min(earliest, start)
            if run["conclusion"] == "success":
                return start
            if run["conclusion"] == "cancelled":
                continue
            # Discovery always runs first. Avoid enumerating the whole matrix.
            jobs = get(f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100")
            if any(
                job["name"] == "fetch_patches" and job["conclusion"] == "success"
                for job in jobs["jobs"]
            ):
                return start
        if len(runs) < 100:
            # Include the first poll's original bootstrap interval.
            return max(floor, earliest - timedelta(minutes=15))
    raise RuntimeError("Could not locate the previous poll within 1000 runs")


def main():
    sys.path.insert(0, str(Path.cwd() / "scripts"))
    from create_timestamp_files import write_timestamps

    def get(path):
        repo = os.environ["GITHUB_REPOSITORY"]
        return json.loads(
            subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"])
        )

    current = get(f"actions/runs/{int(os.environ['GITHUB_RUN_ID'])}")
    if current["event"] != "schedule":
        raise ValueError("Expected a scheduled poll")
    start = poll_start(get, current)
    write_timestamps(
        current["created_at"].removesuffix("Z"), start.replace(tzinfo=None).isoformat()
    )


if __name__ == "__main__":
    main()
