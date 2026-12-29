"""Render the pre-commit issue and Patchwork verdict from the comparison job."""

import json
import os
from collections import Counter
from pathlib import Path
import re


# The evidence artifact remains the complete, per-board record. Recognize only
# the verified rows emitted by the pinned precommit_evidence.py formatter.
TRANSITION = re.compile(
    r"- PASS → FAIL × ([1-9][0-9]*)( \([0-9]+ timed out\))?: "
    r"((?:linux|newlib) \w+ \w+, (gcc|g\+\+|gfortran) <code>[^<]+</code>) "
    r"(<code>[^<]+</code> <code>[^<]+</code>)"
)


REVIEW = re.compile(r"- For review, ([A-Z]+) × ([1-9][0-9]*)\b")


def review_counts(details):
    counts = Counter()
    for line in details.splitlines():
        if match := REVIEW.match(line):
            counts[match[1]] += int(match[2])
    return counts


def review_summary(details, expected):
    """Keep new failures visible even when the full comparison is truncated."""
    counts = review_counts(details)
    if not counts or sum(counts.values()) != expected:
        return ""
    parts = [f"{n} {kind}" for kind, n in sorted(counts.items())]
    message = "For review, outside the verified PASS → FAIL count · " + ", ".join(parts)
    # The third code span holds the test name, after board and driver.
    files = Counter()
    for line in details.splitlines():
        match = REVIEW.match(line)
        if not match or match[1] not in ("FAIL", "UNRESOLVED"):
            continue
        spans = re.findall(r"<code>([^<]*)</code>", line)
        if len(spans) == 3 and (source := spans[2].split()):
            if re.fullmatch(r"[\w./+-]{1,160}", source[0]):
                files[source[0]] += int(match[2])
    if files:
        message += "\n\nMost frequent FAIL or UNRESOLVED results\n\n" + "\n".join(
            f"- <code>{name}</code> × {n}" for name, n in files.most_common(3)
        )
    return message


def compact_evidence(details, confirmed):
    """Show an identical list of failures once with every affected board."""
    if len(details) > 6000:
        return summarize_large_report(details, confirmed)
    lines = details.split("\n")
    rows = {}
    total = 0
    for index, line in enumerate(lines):
        if match := TRANSITION.fullmatch(line):
            count, timeout, board, tool, check = match.groups()
            total += int(count)
            rows.setdefault((tool, board), []).append(
                (index, (int(count), timeout or "", check))
            )
    if total != confirmed:
        return details

    groups = {}
    for (tool, board), entries in rows.items():
        key = tuple(item for _, item in entries)
        groups.setdefault((tool, key), []).append(board)
    for (tool, checks), boards in groups.items():
        if len(boards) < 2:
            continue
        per_board = sum(n for n, _, _ in checks)
        size = per_board * len(boards)
        block = [
            "",
            f"### {size} PASS → FAIL transitions ({per_board} per board)",
            "",
            *(f"- {board}" for board in boards),
            "",
            "The same checks failed on each of these boards.",
            "",
            *(f"- {n} × {check}{note}" for n, note, check in checks),
            "",
        ]
        for board in boards:
            for index, _ in rows[tool, board]:
                lines[index] = None
        lines[rows[tool, boards[0]][0][0]] = "\n".join(block)
    compact = "\n".join(line for line in lines if line is not None)
    return compact if len(compact) < len(details) else details


def summarize_large_report(details, confirmed):
    """Keep coverage gaps and representative diagnostics above the artifact links."""
    header, _, rows = details.partition("\n\n- ")
    # The first list may contain gaps, followed by a blank line and the results.
    if header.endswith("### Incomplete test coverage"):
        gaps, _, rows = rows.partition("\n\n")
        header += "\n\n- " + gaps
    elif rows:
        rows = "- " + rows
    if len(header) > 2400:
        header = (
            "\n".join(header[:2300].splitlines()[:-1])
            + "\n\nAdditional details are in the evidence artifact."
        )
    counts = Counter()
    examples = {}
    execution_count = 0
    executions = []
    crash = None
    for line in rows.splitlines():
        if match := TRANSITION.fullmatch(line):
            target = match[3].split(" <code>", 1)[0]
            counts[target] += int(match[1])
            # A compiler crash can bury a single execution failure even on the
            # same board. Keep its options and any DejaGnu timeout annotation.
            if match[5].endswith(" execution test</code>"):
                execution_count += int(match[1])
                if len(executions) < 3 and len(line) <= 700:
                    executions.append(line)
            elif len(match[5]) <= 500:
                examples.setdefault(target, match[5])
        if (
            not crash
            and "(internal compiler error:" in line
            and line.startswith(("- For review, FAIL × ", "- PASS → FAIL × "))
        ):
            crash = line

    parts = [header]
    if counts and sum(counts.values()) == confirmed:
        parts.append("### Verified transitions by target and compiler")
        parts.extend(f"- {name} · {count:,}" for name, count in counts.most_common())
        if execution_count:
            parts.append("### Execution test failures")
            parts.append(
                f"Execution tests account for {execution_count:,} of the verified transitions above."
            )
            parts.extend(executions)
        if examples:
            parts.append("### Examples")
            parts.extend(
                f"- {name} · {examples[name]}"
                for name in sorted(examples, key=counts.get, reverse=True)[:3]
            )
    elif confirmed:
        parts.append("See the full comparison for the verified transitions.")
    if crash and len(crash) <= 700:
        parts.extend(["### Observed compiler diagnostic", crash])
    parts.append(
        "The evidence artifact contains the full comparison and links to the raw results."
    )
    return "\n\n".join(parts)


def read_evidence(directory):
    result = json.loads((directory / "verdict.json").read_text())
    if not isinstance(result, dict) or type(result.get("complete")) is not bool:
        raise ValueError("missing coverage decision")
    for key in ("confirmed", "unverified"):
        if type(result.get(key)) is not int or result[key] < 0:
            raise ValueError("invalid result count")
    details = (directory / "evidence.md").read_text().strip()
    if not details:
        raise ValueError("missing comparison details")
    return result, details


def render(root, comparison_ok, aggregate_ok, evidence_ok, *, workers_ok=True):
    labels = set()
    details = []
    incomplete = not comparison_ok or not workers_ok
    if not workers_ok:
        details.append(
            "One or more targets did not finish successfully. Check the build status and the run logs."
        )
    if not comparison_ok:
        details.append("The comparison job did not finish successfully.")

    legacy = ""
    if aggregate_ok:
        try:
            _, separator, legacy = (
                (root / "temp_comment.md").read_text().partition("\n---\n")
            )
            if not separator or not legacy.strip():
                raise ValueError("empty aggregate report")
            labels = set((root / "labels.txt").read_text().strip().split(",")) & {
                "new-regressions",
                "resolved-regressions",
                "build-failure",
                "testsuite-failure",
                "invalid",
            }
        except (OSError, ValueError):
            aggregate_ok = False
            legacy = ""
    if not aggregate_ok:
        incomplete = True
        details.append("The filtered comparison report is unavailable.")
    if labels & {"build-failure", "testsuite-failure", "invalid"}:
        incomplete = True

    confirmed = unverified = 0
    if evidence_ok:
        try:
            verdict, evidence = read_evidence(root / "evidence")
            confirmed, unverified = verdict["confirmed"], verdict["unverified"]
            incomplete |= not verdict["complete"]
            if (
                verdict["complete"]
                and unverified
                and (summary := review_summary(evidence, unverified))
            ):
                details.append(summary)
            details.append(compact_evidence(evidence, confirmed))
        except (OSError, ValueError):
            evidence_ok = False
    if not evidence_ok:
        incomplete = True
        details.append("The verified comparison report is unavailable.")

    if "new-regressions" in labels:
        labels.remove("new-regressions")
        if evidence_ok and not (confirmed or unverified):
            incomplete = True
            details.append(
                "The filtered report lists new observations that could not be "
                "matched to the raw comparison."
            )
    if incomplete:
        labels.add("invalid")
    if confirmed:
        labels.add("new-regressions")
        state = "fail"
        transition = "transition" if confirmed == 1 else "transitions"
        description = f"{confirmed} verified PASS to FAIL {transition}"
        if incomplete:
            description += " with incomplete coverage"
    elif incomplete:
        state = "warning"
        description = "Testsuite comparison incomplete"
        if "build-failure" in labels:
            description += " after a build failure"
    elif unverified:
        state = "warning"
        description = "Newly observed test results need review"
    else:
        state = "success"
        description = "Complete testsuite comparison found no new regressions"

    if len(legacy) > 4000:
        details.append(
            "The filtered report is available in the summary and log artifacts."
        )
    elif legacy:
        # The shared aggregate includes cases with no comparable prior outcome.
        legacy = legacy.replace("|New Failures|gcc|", "|Newly observed results|gcc|")
        legacy = legacy.replace(
            "\n## New Failures Across All Affected Targets",
            "\n## Newly observed results across affected targets",
        ).replace(
            "\n## Architecture Specific New Failures",
            "\n## Newly observed results by architecture",
        )
        details.append(legacy.strip())
    (root / "comment.md").write_text(
        "\n\n".join(["## Testsuite Status", f"**{description}.**", *details]) + "\n"
    )
    return state, description, ",".join(sorted(labels))


# Keep the default retry policy unless every coverage gap is a missing
# candidate driver and the affected board/tool has both an ICE and a
# verified regression. Match the pinned formatter before comment trimming.
DRIVER_GAP = re.compile(
    r"- ((?:linux|newlib) \w+ \w+, (?:gcc|g\+\+|gfortran)): "
    r"no candidate results for <code>[^<]+</code> on (<code>[^<]+</code>)"
)


def partial_ice(path):
    with path.open() as stream:
        for line in stream:
            if line.strip() == "### Incomplete test coverage":
                break
        else:
            return False
        if next(stream, "").strip():
            return False
        affected = set()
        for line in stream:
            if not line.strip():
                break
            match = DRIVER_GAP.fullmatch(line.rstrip())
            if not match:
                return False
            affected.add(" ".join(match.groups()))
        if not affected:
            return False

        crashes = set()
        failures = set()
        for line in stream:
            if match := TRANSITION.fullmatch(line.rstrip()):
                failures.add(match[3])
            if "(internal compiler error:" in line and line.startswith(
                ("- For review, FAIL × ", "- PASS → FAIL × ")
            ):
                for board in affected:
                    if f": {board} " in line:
                        crashes.add(board)
            if affected <= crashes & failures:
                return True
    return False


if __name__ == "__main__":
    state, description, labels = render(
        Path.cwd(),
        os.environ["COMPARISON_JOB"] == "success",
        os.environ["AGGREGATE_STEP"] == "success",
        os.environ["EVIDENCE_STEP"] == "success",
        workers_ok=os.environ["WORKERS_OK"] == "true",
    )
    ice = (
        state == "fail"
        and "invalid" in labels.split(",")
        and "build-failure" not in labels.split(",")
        and os.environ["WORKERS_OK"] == "true"
        and os.environ["COMPARISON_JOB"] == "success"
        and os.environ["AGGREGATE_STEP"] == "success"
        and partial_ice(Path("evidence/evidence.md"))
    )
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(
            f"partial_ice={str(ice).lower()}",
            f"state={state}",
            f"description={description}",
            f"labels={labels}",
            sep="\n",
            file=output,
        )
