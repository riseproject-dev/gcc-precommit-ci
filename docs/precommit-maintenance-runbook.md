# Pre-Commit Maintenance Runbook

The RISE pre-commit service polls the GCC Patchwork project, applies relevant
RISC-V patch series to a known post-commit baseline and trunk, runs lint/build/
testsuite checks, records details in RISE GitHub issues, and optionally posts
the result back to Patchwork.

## Routine Queue Check

Review the most recent `Patchworks` workflow on every on-call pass:

1. Confirm every relevant patch in the polling interval produced a patch
   artifact and a RISE issue. The scheduled `Downtime-Runner` is a recovery path,
   not a substitute for checking the queue.
2. For a patch that was not tested, dispatch `Patchworks` manually with its
   Patchwork patch ID. Record the manual run URL on any incident issue.
3. Review failed jobs for runner loss, source/Patchwork timeouts, artifact
   expiry, disk pressure, or rate limiting before treating them as patch
   failures.
4. Confirm the reported baseline issue is a RISE post-commit issue carrying
   `valid-baseline`. Check that all baseline sum links use the production
   run in the issue's `Associated run is` line. Candidate sums come from
   the current pre-commit run. A second trunk build of the same GCC revision
   can have different results. Never mix artifacts across the two runs.
   For a manual replay, request a GCC revision with a valid baseline issue.
   The selector uses the newest eligible issue for that revision.

Polling, downtime recovery, PR replay and ordinary manual runs select GCC
patches whose subject identifies RISC-V or whose diff changes a RISC-V target
path. Earlier patches in a series can still be applied as prerequisites.

## Testing a generic GCC change on RISC-V

For a middle-end fix that affects RISC-V, run **Staging** on `main`, enter
one GCC Patchwork patch ID and check `include_generic_patch`. Leave the
timestamp blank. For example, to test the fix proposed for post-commit #473,
run the following command.

```sh
gh workflow run staging.yaml -R riseproject-dev/gcc-precommit-ci --ref main \
  -f patch_id=154213 -f include_generic_patch=true
```

The run applies the series through that patch and compares only that prefix
against the usual baseline. Review the Staging issue and Actions logs on
GitHub. Staging never posts checks to Patchwork.

## Catching up after downtime

Each live poll admits up to two patches at a time. Each patch can run all three
builds concurrently. Independent polls can share the pool during a long series.

After a failed Patchwork request, check the next scheduled poll's time range.
It starts at the last successful `fetch_patches` job, rounded down to a quarter
hour, and includes the usual 15-minute overlap. A long outage splits at noon
UTC yesterday. Check the downtime scan for the earlier period.

If a poll reuses a result, follow the run link in `previous-comparison`.
The patch ID, baseline SHA and run ID, trunk tip, workflow revision and
publication mode must match. A `reported-apply-failure` artifact means both revisions rejected
the patch and the hosted job reported it. No build ran. To retry the same
inputs, use a manual dispatch or rerun the original workflow.

For a large regression, the issue can list several boards together when the
same checks fail with identical counts and timeout annotations. The verdict
counts each transition. Large summaries also list up to three verified
execution failures with their compiler options and any timeout annotations.
These are included in the board totals. Check them separately when the
same report contains a compiler crash. The comparison artifact retains
every original row.

`Downtime-Runner` checks every two hours. It scans at most one UTC day
per run up to yesterday at noon. A fresh installation starts one day before
that cutoff. The last successful `downtime_runner_success` artifact holds
the next start time. Check the window and the final `checkpoint` job when a
scan stalls. A failed download, cancelled run or failed matrix leaves the
old checkpoint in place. An incomplete comparison blocks the checkpoint for that run.
A confirmed regression with complete evidence can advance it.

Each batch tests at most four patches sequentially. A partial batch leaves
the checkpoint in place. The next scan filters out completed work and creates
a fresh source archive if more patches remain. Recovery skips committed and
superseded patches as targets, keeping prerequisites of active series members.
If the archive is missing, ambiguous, empty or within six hours of expiry,
`previous-comparison` fails before creating an issue or queuing builds.

In shadow mode the recovery scan checks for a successful hosted result or
a reported failure to apply to both GCC revisions. The same Patchwork ID
can have an older baseline or workflow revision. This check only answers
whether the patch was handled. Live polling still matches the exact comparison.
An artifact alone, an in-progress job or a Staging run cannot satisfy recovery.
With scheduled publication enabled, missing Patchwork checks still need
recovery. Manual runs and explicit reruns remain available.

### Repeated compiler crashes during shadow recovery

The recovery summary shows the daily windows left through yesterday at
12:00 UTC. A warning after 24 hours without a new checkpoint calls for
checking the active matrix and the oldest retry. A large backlog can still
be advancing. The eight most recent failed scheduled batches also inform
retry order when setup or download failed before a patch archive existed.

Read `review_by_series` in the `recovery-plan` artifact to find the earliest
affected prefix of each series. Every patch keeps both evidence links.
Later prefixes include earlier patches and may have independent failures.

Recovery schedules untested patches before retries of reported incomplete
comparisons. It leaves the original series prerequisites intact. If the two
most recent reported holds for a Patchwork ID come from distinct scheduled
recovery runs and both have a successful `Record partial ICE` step, the next
scan lists both run links in its job summary and sets that patch aside for
manual review. Earlier reports without the step only affect queue order.

The step requires a published GitHub report, a verified regression and an
internal compiler error on every board and language with missing candidate
test drivers. Missing archives, incomplete DejaGnu summaries and other
coverage gaps remain retryable. The issue stays open with its failure and
incomplete coverage visible. No successful comparison receipt is created.
Use `Patchworks` with the patch ID to retest. Live polls, manual replays and
recovery with Patchwork publication enabled do not use this exception.

## Shadow And Production Modes

Keep `PATCHWORK_REPORTING_ENABLED` unset or set to `false` during shadow
testing. GitHub issues, artifacts, builds, and comparisons still run, but no
Patchwork check may be written. Logs must explicitly say that reporting was
skipped.

### Scheduled final checks

Set `PATCHWORK_REPORTING_ENABLED` to `final` and `PATCHWORK_CHECK_USERNAME` to
the reporter's exact Patchwork username. Store `PATCHWORK_FINAL_TOKEN` in the
`patchwork-final` environment restricted to the `main` branch. Leave
`PATCHWORK_TEST_PILOT` unset. Set the reporting variable to `false` to pause
publication. Cancel any already queued publication job when pausing urgently.

After each scheduled batch, the hosted reporter checks the issue, series order,
baseline run and all board results. Only the publisher reads the environment
secret. It publishes one `toolchain-ci-rise-test` check per eligible patch.
Manual runs, incomplete results, builds and lint do not post checks in this mode.

Each prefix includes its prerequisites. An intermediate prefix that adds no
verified failures to a comparable previous prefix reports a warning when
failures remain. The last patch always carries the full series verdict.
Missing or different prior evidence leaves the baseline verdict in effect.
Unpaired results such as new tests and XPASS are listed separately.

After a publishing error, check the patch and the report URL. Rerun failed
jobs in the original run. The publisher reads back each check, skips existing
final results and never retries a POST in place. Recovery waits for reporting
before advancing its checkpoint.

### Legacy all-stage reporting and manual pilot

Before enabling all-stage writes

- set `PATCHWORK_API` to a RISE service-account token;
- set `PATCHWORK_CHECK_USERNAME` to that account's Patchwork username;
- set `PATCHWORK_OVERRIDE_USERS` to an exact comma-separated list of designated
  GitHub maintainers (no spaces); organization membership alone is not enough;
- verify emitted contexts use the `toolchain-ci-rise-` prefix;
- run one real patch in shadow mode and compare it with the legacy result;
- restrict manual result overrides to designated repository maintainers.

For a single testsuite verdict, keep shadow mode and set the repository variable
`PATCHWORK_TEST_PILOT` to `<reviewed 40-character workflow SHA>:<Patchwork ID>`.
Manually dispatch `Patchworks` at that revision with that explicit patch ID.
Only the first attempt may publish a complete testsuite comparison. A build-only
result, an incomplete comparison and intermediate build or lint states stay on
GitHub. Remove the variable after the run and verify the target URL in Patchwork.

To validate all stages before enabling all schedules, set the repository variable
`PATCHWORK_REPORTING_ENABLED` to the full 40-character SHA of the reviewed
workflow revision, then dispatch `Patchworks` at that revision. Only a manual
`Patchworks` run with that exact SHA may publish in this mode. Verify the RISE
check and its target URL on the selected patch before switching the variable to
`true` for normal production reporting or `false` to stop writes.

Set `PATCHWORK_REPORTING_ENABLED=true` only after those checks. A missing token,
non-2xx Patchwork response, unexpected username, or legacy `toolchain-ci-rivos-`
context is a production failure, not a warning to ignore.

Patchwork publishing steps fail their job when the shared helper rejects the
request. In shadow mode the helper exits successfully without sending it.
Missing target reports and invalid aggregate summaries must never be reported
as passing tests.

## Failure Triage

Run **Issue-Closer** manually to preview the issue numbers selected for archival.
The nightly run archives bot-created patch reports at least seven days old once
the recorded Actions run has finished and Patchwork marks the patch committed
or superseded. Assigned or locked reports, reports with human comments, and
those labeled `new-regressions`, `staging` or `bisect` stay open for triage.

Read the testsuite comment and its linked comparison evidence before assigning
a failure to the patch. The Patchwork `test` check uses the following outcomes.

| State | Meaning |
| --- | --- |
| `fail` | The raw DejaGnu results show at least one matching subtest changing from PASS to FAIL. The comment identifies any incomplete targets separately. |
| `warning` | Results need review. A test may be newly observed, a build may have failed, or a comparable baseline or testsuite result may be missing. |
| `success` | The expected matrix was compared and has no verified regression or new result awaiting review. Known failures may still be present in both runs. |

Use the build check for the affected target to diagnose a build failure. Track
reproducible GCC defects in the status issue or upstream bug tracker.

- Apply failures: check series order and prerequisites. Distinguish a patch that
  no longer applies to trunk from an artifact/download failure.
- Build or testsuite failures: compare with the exact post-commit baseline and
  inspect full logs. Do not attribute an existing baseline failure to the patch.
- Flaky tests: update the narrowest applicable pre-commit allowlist and the
  matching post-commit allowlist in the same maintenance change. Include an
  upstream or RISE tracking issue.
- Random infrastructure failures: rerun only after capturing the failure class,
  runner label, and run URL. Repeated cases need an owned incident issue.

For a failed summary job, use **Re-run failed jobs** on the original Actions run
while its artifacts are retained. This preserves the original workflow inputs,
issue/comment IDs, and run artifacts. If those artifacts have expired, dispatch
`Patchworks` again for the patch and inspect the new run's complete results.
`Generate-Summary` is available only through `workflow_call`: its former
standalone dispatch did not supply the issue/comment IDs or source-run context
required to publish a safe report.

The checkpoint advances after a successful scan when no patches remain in
the queue. Review deferred prefixes separately. Failed or cancelled batches
retain the previous checkpoint even if some patches finished successfully.

## Runner Safety

Patch polling and staging metadata lookup run on `ubuntu-24.04`; they do not
wait behind self-hosted builds or require a `ping` runner. Long builds require
`self-hosted`, `linux`, `x64`, and `rise-precommit-regression-07`, with a registration available to
this repository. Each build/test job uses 32 parallel workers.

Provision dependencies using the maintenance account before starting the
runner. Self-hosted jobs only verify prerequisites and must not have sudo.
They erase their own Actions workspace and execute incoming patch code, so use
an isolated, disposable execution environment with a separate workspace from
post-commit. A runner group controls routing; it does not provide execution
isolation. Keep the polling/reporting credentials out of the patch execution
environment when deploying the runner. The reusable `regression-worker.yaml`
workflow receives read-only Actions and repository access. GitHub-hosted jobs
in `test-regression.yaml` publish queued and completed checks. A failed build
links its Actions run even when its optional log preview is unavailable.

## Dependency Updates

Merge shared toolchain changes first. For changes confined to pre-commit patch
selection, update the pre-commit gitlink to the published toolchain revision.
For changes that affect baseline comparability, update post-commit and wait for
a new valid baseline before updating pre-commit. When source submodules change,
bump the `precommit-hosted-sources-` restore/save key in the hosted source job.

## Source download failures

The hosted initialization job keeps its normal source cache. It sends the
dependency checkouts and just two GCC snapshots in the `gcc-sources-<baseline>`
artifact. The hosted apply job uses its full history for three-way application.
It uploads the resulting commits as `applied-<patch ID>-<commit>`. The disposable
worker verifies the selected base and checks out the reported commit. The tip
is the base only for a build-only result. The source ZIP stores the dependency
trees together as `dependencies.tar.xz` and the GCC Git pack without recompression.
Workers need `xz-utils` to unpack the dependency trees.

If a download times out, compare the snapshot size in the initialization log
with the byte offsets in the worker log. A retry resumes the same artifact.
Transfers have a 135-minute budget. A growing download at least 75% complete
can use up to 45 additional minutes. The overall limit is eight requests,
with at most three consecutive stalls.
Queued and completed reports share a per-comment queue so that simultaneous
targets keep one another's rows. Only the comment writers are serialized.
If checkout fails, compare the hosted `Packed` line with the selected base
and patched hash. A missing pack or mismatched revision must fail the build.
Keep cross-job writable caches out of the worker. A new workflow revision
takes effect on new runs. Rerunning an older workflow retains its original
archive format.

## Incident Stop Controls

To stop external writes immediately, set `PATCHWORK_REPORTING_ENABLED=false`.
Disable the pre-commit schedules if issue or artifact creation is also unsafe.
Do not delete historical issues, Actions runs, artifacts, or Patchwork checks;
they are required for audit and debugging. Revoke a suspected token and rotate
it before resuming.
