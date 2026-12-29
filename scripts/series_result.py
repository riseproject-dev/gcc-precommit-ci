"""Compare complete cumulative GCC results for adjacent Patchwork prefixes."""

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re

from precommit_result import TRANSITION, review_counts

MATRIX = Path(__file__).resolve().parents[1] / "configure-scripts/precommit-matrix.json"
TARGETS = {
    "{mode} {arch} {abi}".format(**row) for row in json.loads(MATRIX.read_text())
}
SUMS = re.compile(
    r"- (.+?): \[baseline sums\]\(https://github\.com/riseproject-dev/"
    r"gcc-postcommit-ci/actions/runs/([0-9]+)/artifacts/([0-9]+)\) · "
    r"\[candidate sums\]\(https://github\.com/riseproject-dev/"
    r"gcc-precommit-ci/actions/runs/([0-9]+)/artifacts/[0-9]+\)"
)


@dataclass
class Comparison:
    baseline: str
    sources: dict
    failures: Counter
    review: Counter
    url: str


def comparison(verdict, evidence, url, baseline, baseline_run, run):
    """Reject partial, mixed or unrecognized evidence instead of assuming zero."""
    n, u = verdict["confirmed"], verdict["unverified"]
    if (
        verdict["complete"] is not True
        or type(n) is not int
        or type(u) is not int
        or min(n, u) < 0
    ):
        raise ValueError("incomplete comparison")
    lines = evidence.splitlines()
    heading = f"Confirmed PASS → FAIL: {n}. Newly observed results needing review: {u}."
    if (
        not re.fullmatch("[0-9a-f]{40}", baseline)
        or not re.fullmatch(
            rf"Baseline <code>{baseline}</code> · patched GCC <code>[0-9a-f]{{40}}</code>",
            lines[2],
        )
        or lines[4] != heading
        or "### Incomplete test coverage" in lines
    ):
        raise ValueError("comparison header mismatch")

    sources = {}
    failures = Counter()
    review = review_counts(evidence)
    for line in lines:
        if row := SUMS.fullmatch(line):
            target, source_run, artifact, candidate_run = row.groups()
            if (
                source_run != str(baseline_run)
                or candidate_run != str(run)
                or target in sources
            ):
                raise ValueError("unexpected evidence source")
            sources[target] = (source_run, artifact)
        elif row := TRANSITION.fullmatch(line):
            count, timeout, board, _, check = row.groups()
            if board.split(",", 1)[0] not in TARGETS:
                raise ValueError("unknown target")
            failures[board, check, timeout] += int(count)
        elif line.startswith("- PASS → FAIL"):
            raise ValueError("unrecognized transition")
    if (
        sources.keys() != TARGETS
        or sum(failures.values()) != n
        or sum(review.values()) != u
    ):
        raise ValueError("coverage or result count mismatch")
    return Comparison(baseline, sources, failures, review, url)


def verdict_for(index, total, current, previous):
    """Keep the last patch accountable for the entire series."""
    n = sum(current.failures.values())
    state = "fail" if n else ("warning" if current.review else "success")
    prefix = f"1-{index}" if index > 1 else "1"
    description = f"{prefix}/{total} vs GCC {current.baseline[:12]}: {n} PASS to FAIL"
    note = f"**Series through {index}/{total}** · {n} PASS → FAIL vs baseline"
    if (
        previous
        and index > 1
        and (
            previous.baseline == current.baseline
            and previous.sources == current.sources
        )
    ):
        added = sum((current.failures - previous.failures).values())
        removed = sum((previous.failures - current.failures).values())
        description += f" (+{added}/-{removed} vs prior)"
        note += f" · +{added}/−{removed} vs [previous prefix]({previous.url})"
        if n and not added and index < total:
            state = "warning"
            note += " · All remaining transitions were already present."
    elif index > 1:
        note += " · No comparable previous prefix in this run."
    if index == total and index > 1:
        note += " · Final verdict covers the whole series."
    if current.review:
        description += " · review " + ", ".join(
            f"{count} {kind}" for kind, count in sorted(current.review.items())
        )
    return dict(state=state, target_url=current.url, description=description), note
