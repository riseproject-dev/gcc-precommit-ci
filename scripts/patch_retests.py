"""Index open reports for the same Patchwork series prefix without judging patches."""

from collections import defaultdict
import json
import os
from pathlib import Path
import re
import subprocess


def group_reports(issues):
    groups = defaultdict(dict)
    skipped = set()
    for issue in issues:
        if (
            "pull_request" in issue
            or issue["state"] != "open"
            or issue["user"]["login"] != "github-actions[bot]"
            or not issue["title"].startswith("Patch Status ")
        ):
            continue
        body = (issue["body"] or "").replace("\r\n", "\n")
        series = re.findall(
            r"^Associated series: https://patchwork\.sourceware\.org/project/gcc/list/\?series=([1-9][0-9]*)$",
            body,
            re.M,
        )
        patches = re.findall(r"^Patch id: ([1-9][0-9]*)$", body, re.M)
        positions = re.findall(r"^Applied patches: 1 -> ([1-9][0-9]*)$", body, re.M)
        number = issue["number"]
        if (
            not len(series) == len(patches) == len(positions) == 1
            or not issue["title"].startswith(f"Patch Status {series[0]}-")
            or not issue["title"].endswith(f"-{positions[0]}")
        ):
            skipped.add(number)
            continue
        key = (int(series[0]), int(positions[0]), int(patches[0]))
        labels = sorted(label["name"] for label in issue["labels"])
        groups[key][number] = dict(issue=number, labels=labels)

    retests = []
    for (series, position, patch), reports in groups.items():
        if len(reports) < 2:
            continue
        retests.append(
            dict(
                series=series,
                position=position,
                patch=patch,
                reports=[reports[n] for n in sorted(reports, reverse=True)],
            )
        )
    return dict(
        reports=sum(map(len, groups.values())),
        prefixes=len(groups),
        retests=sorted(
            retests, key=lambda group: group["reports"][0]["issue"], reverse=True
        ),
        skipped=sorted(skipped),
    )


def summary(repo, report):
    yield "### Open Patchwork retests"
    yield ""
    yield f"{report['reports']} reports cover {report['prefixes']} series prefixes. {len(report['retests'])} prefixes have multiple reports."
    yield "Reports may use different GCC baselines or tips. A missing regression label does not establish a pass."
    if report["skipped"]:
        yield f"Skipped {len(report['skipped'])} reports with missing or inconsistent IDs. See the JSON artifact."
    for group in report["retests"]:
        series = group["series"]
        links = []
        for row in group["reports"]:
            labels = row["labels"]
            flags = [
                x for x in ("staging", "invalid", "new-regressions") if x in labels
            ]
            note = " (" + ", ".join(flags) + ")" if flags else ""
            issue = row["issue"]
            links.append(f"[#{issue}](https://github.com/{repo}/issues/{issue}){note}")
        yield ""
        yield f"- [Series {series}](https://patchwork.sourceware.org/project/gcc/list/?series={series}) · through patch {group['position']} · Patchwork {group['patch']}"
        yield "  - " + ", ".join(links)


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    rows = subprocess.check_output(
        [
            "gh",
            "api",
            "--paginate",
            "--jq",
            ".[] | @json",
            f"repos/{repo}/issues?state=open&sort=created&direction=asc&per_page=100",
        ],
        timeout=240,
    )
    report = group_reports(json.loads(row) for row in rows.splitlines())
    Path("patch-retests.json").write_text(json.dumps(report, indent=2) + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
        print("\n".join(summary(repo, report)), file=output)
