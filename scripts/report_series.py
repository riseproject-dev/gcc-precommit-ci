"""Join hosted reports after all patches finish, in series order."""

from io import BytesIO
import json
import os
import re
import subprocess
from zipfile import ZipFile

from publish_patchwork import REPO, request
from series_result import comparison, verdict_for

BASE = f"https://github.com/{REPO}"
BLOCKING = {
    "invalid",
    "build-failure",
    "testsuite-failure",
    "source-restore-failure",
    "apply-failure",
    "staging",
}


def gh(path, *, raw=False, body=None):
    args = ["gh", "api", f"repos/{REPO}/{path}"]
    if body:
        args.extend(["--method", "PATCH", "--input", "-"])
    data = subprocess.check_output(
        args, input=json.dumps({"body": body}).encode() if body else None, timeout=90
    )
    return data if raw else json.loads(data)


def bot(item):
    return item["user"]["login"] == "github-actions[bot]"


def load_evidence(comment, baseline, baseline_run, run):
    body = comment["body"]
    (artifact,) = re.findall(
        rf"(?m)^\[Complete comparison evidence\]\({BASE}/actions/runs/{run}/artifacts/([0-9]+)\)$",
        body,
    )
    path = "actions/artifacts/" + artifact
    meta = gh(path)
    if (
        str(meta["workflow_run"]["id"]) != str(run)
        or meta["expired"]
        or not 0 < meta["size_in_bytes"] <= 5_000_000
    ):
        raise ValueError("invalid comparison artifact")
    with ZipFile(BytesIO(gh(path + "/zip", raw=True))) as files:
        if (
            sorted(files.namelist()) != ["evidence.md", "verdict.json"]
            or sum(i.file_size for i in files.infolist()) > 32_000_000
        ):
            raise ValueError("unexpected comparison archive")
        verdict = json.loads(files.read("verdict.json"))
        evidence = files.read("evidence.md").decode()
    result = comparison(
        verdict, evidence, comment["html_url"], baseline, baseline_run, run
    )
    count = verdict["confirmed"]
    heading = (
        "Newly observed test results need review"
        if result.review
        else "Complete testsuite comparison found no new regressions"
    )
    if count:
        heading = f"{count} verified PASS to FAIL transition" + (
            "s" if count != 1 else ""
        )
    if not body.startswith(f"## Testsuite Status\n\n**{heading}.**\n"):
        raise ValueError("hosted verdict mismatch")
    return result


def issues_for_run(run):
    started = gh(f"actions/runs/{run}")["created_at"]
    result = {}
    for page in range(1, 11):
        items = gh(f"issues?state=all&since={started}&per_page=100&page={page}")
        for issue in items:
            if (
                bot(issue)
                and "pull_request" not in issue
                and f"Logs can be found in the associated Github Actions run: {BASE}/actions/runs/{run}"
                in (issue["body"] or "").splitlines()
            ):
                result.setdefault(issue["title"], []).append(issue)
        if len(items) < 100:
            return result
    raise ValueError("too many issues to identify this run unambiguously")


def collect(target, issues, series, baseline, baseline_run, run):
    name = target["patch_name"]
    patch = int(target["patch_id"])
    sid, _, index = name.split("-")
    index = int(index)
    matches = issues.get("Patch Status " + name, [])
    if not matches:
        return None  # an earlier hosted receipt can skip this patch
    (issue,) = matches
    labels = {label["name"] for label in issue["labels"]}
    if labels & BLOCKING:
        return None
    if sid not in series:
        series[sid] = request(f"series/{int(sid)}/")
    info = series[sid]
    total = info["total"]
    if info["id"] != int(sid) or not 1 <= index <= total:
        raise ValueError("unexpected series position")
    if not info["received_all"] or len(info["patches"]) != total:
        return None
    member = info["patches"][index - 1]
    required = {
        f"Patch id: {patch}",
        f"Applied patches: 1 -> {index}",
        f"Associated series: https://patchwork.sourceware.org/project/gcc/list/?series={sid}",
        f"Last patch applied: {member['web_url']}",
    }
    if member["id"] != patch or not required.issubset(issue["body"].splitlines()):
        raise ValueError("patch or prefix mismatch")

    number = issue["number"]
    comments = gh(f"issues/{number}/comments?per_page=100")
    tests = [
        c for c in comments if bot(c) and c["body"].startswith("## Testsuite Status\n")
    ]
    if not tests:
        return None
    (comment,) = tests
    if "[Complete comparison evidence]" not in comment["body"]:
        return None
    if comment["html_url"] != f"{BASE}/issues/{number}#issuecomment-{comment['id']}":
        raise ValueError("unexpected comment URL")
    current = load_evidence(comment, baseline, baseline_run, run)
    if bool(current.failures) != ("new-regressions" in labels):
        raise ValueError("issue labels disagree with comparison")
    return (sid, index), (patch, total, current, comment)


def annotate(comment, note):
    # Reuse the hosted test report and leave all evidence and links intact.
    marker = "<!-- rise-series-verdict -->"
    body = comment["body"]
    if marker in body:
        return
    title, verdict, rest = body.split("\n\n", 2)
    updated = "\n\n".join([title, verdict, f"{marker}\n{note}", rest])
    if len(updated.encode()) <= 65536:
        gh(f"issues/comments/{comment['id']}", body=updated)


def prepare(rows, summary):
    for (sid, index), (patch, total, current, comment) in sorted(rows.items()):
        prior = rows.get((sid, index - 1))
        result, note = verdict_for(index, total, current, prior[2] if prior else None)
        print(
            f"- [Patch {patch}]({current.url}) · {result['state']} · {note}",
            file=summary,
        )
        if total > 1:
            annotate(comment, note)
        yield patch, result


def main():
    run = os.environ["GITHUB_RUN_ID"]
    issues = issues_for_run(run)
    series, rows = {}, {}
    for target in json.loads(os.environ["PATCH_TARGETS"]):
        row = collect(
            target,
            issues,
            series,
            os.environ["BASELINE"],
            os.environ["BASELINE_RUN"],
            run,
        )
        if row is None:
            print(f"Patch {target['patch_id']} · no eligible comparison in this run")
            continue
        position, item = row
        if position in rows:
            raise ValueError("duplicate series position")
        rows[position] = item
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        reports = list(prepare(rows, summary))
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print("reports=" + json.dumps(reports, separators=(",", ":")), file=output)


if __name__ == "__main__":
    main()
