"""Render the pre-commit issue and Patchwork verdict from the comparison job."""

import json
import os
from pathlib import Path
import re


# The evidence artifact remains the complete, per-board record. Recognize only
# the verified rows emitted by the pinned precommit_evidence.py formatter.
TRANSITION = re.compile(
    r"- PASS → FAIL × ([1-9][0-9]*)( \([0-9]+ timed out\))?: "
    r"((?:linux|newlib) \w+ \w+, (gcc|g\+\+|gfortran) <code>[^<]+</code>) "
    r"(<code>[^<]+</code> <code>[^<]+</code>)"
)


def compact_evidence(details, confirmed):
    """Show an identical list of failures once with every affected board."""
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


def render(root, comparison_ok, aggregate_ok, evidence_ok):
    labels = set()
    details = []
    incomplete = not comparison_ok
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

    if legacy:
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
    )
    ice = (
        state == "fail"
        and "invalid" in labels.split(",")
        and "build-failure" not in labels.split(",")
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
