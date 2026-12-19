# RISE Pre-Commit CI Cutover

## Architecture

`riseproject-dev/gcc-precommit-ci` consumes `riseproject-dev/riscv-gnu-toolchain-ci`
as the shared CI script submodule on the `build-frequent` branch. Patch
discovery continues to read the upstream GCC Patchwork project. Baseline
selection and comparison artifacts come from `riseproject-dev/gcc-postcommit-ci`.
Patchwork check detail links point back to issues and comments in the RISE
pre-commit repository.

The normal data flow is:

1. `patchworks.yaml` discovers new GCC Patchwork patches and stores patch URL
   artifacts in this repository.
2. `init-submodules.yaml` restores or initializes GCC source submodules.
3. `run-checks.yaml`, `lint.yaml`, and `test-regression.yaml` create RISE
   status issues and comments.
4. `generate-precommit-summary.yaml` reads RISE post-commit baseline artifacts
   and produces comparison summaries.
5. `post_check_to_patchworks.py` posts Patchwork checks only when
   `PATCHWORK_REPORTING_ENABLED` is exactly `true`.

## Repository Settings

- Actions must be enabled for all workflows.
- The default branch should be `main`.
- Issues must be enabled because CI status is tracked through repository issues.
- The `production` environment must exist for jobs that post status, fetch
  baselines, or update Patchwork.
- Workflow token permissions should default to read-only. Jobs that create or
  update issues need `issues: write`; jobs that download artifacts from the
  current repository need Actions artifact read access.
- Branch protection should require the pre-pull-request workflow, including the
  migration ownership guard.

## Secrets And Variables

| Name | Scope | Minimum permissions | Purpose | Required before |
| --- | --- | --- | --- | --- |
| `PATCHWORK_API` | Repository or organization secret | GCC Patchwork check write access for a RISE-managed service account | Post Patchwork check results | Production cutover |
| `PATCHWORK_CHECK_USERNAME` | Repository variable | Patchwork username, not a token | Identifies checks written by the RISE account during recovery scans | Shadow validation |
| `PATCHWORK_REPORTING_ENABLED` | Repository variable | `false` for shadow, a reviewed full commit SHA for a manual pilot, or `true` for production | Enables reporting for the selected mode | Shadow testing can run while unset |
| `PATCHWORK_TEST_PILOT` | Repository variable | Optional `<workflow SHA>:<Patchwork ID>` during shadow testing | Publishes one selected manual patch's complete testsuite verdict on the first attempt | Remove after verification |
| `PATCHWORK_OVERRIDE_USERS` | Repository variable | Comma-separated GitHub logins, without spaces | Allows only designated maintainers to issue manual Patchwork result commands | Production cutover |
| `RISE_CI_READ_TOKEN` | Repository or organization secret | Read Actions artifacts and metadata from `riseproject-dev/gcc-postcommit-ci` | Download baseline sum files | First pre-commit comparison |
| `GIST_TOKEN` | Repository or organization secret | Create gists from a RISE-managed account | Store oversized build or summary excerpts | Only needed for large report previews |
| `GITHUB_TOKEN` | Built-in | `contents: read`, `actions: read`, `issues: write` on this repository where jobs require it | Checkout, artifact access, and issue updates | Shadow testing |

Do not use personal GitHub tokens for any of these secrets.

## Runner Inventory

| Workflow/job | Labels | Purpose | Required software | Scope |
| --- | --- | --- | --- | --- |
| `patchworks.yaml/fetch_patches` | `ubuntu-24.04` | Patchwork polling and patch artifact creation | Python dependencies and zip installed by the workflow | GitHub-hosted |
| `staging.yaml/get-patch-info` | `ubuntu-24.04` | Staging patch lookup for pull requests | Python dependencies and zip installed by the workflow | GitHub-hosted |
| `regression-worker.yaml/rerun-timeouts` | `self-hosted`, `linux`, `x64`, `rise-precommit-regression-07` | Long retry builds and tests | GCC build prerequisites, Python, enough disk for toolchain builds | Dedicated RISE runner group |
| `regression-worker.yaml/run-on-self-hosted` | `self-hosted`, `linux`, `x64`, `rise-precommit-regression-07` | Long production build and tests | GCC build prerequisites, Python, enough disk for toolchain builds | Dedicated RISE runner group |

Polling and staging metadata lookup do not consume a self-hosted build slot.
GitHub schedules can be delayed; retain the nightly recovery workflow and check
that polling windows are processed. A separate `ping` runner is no longer needed.

Self-hosted builds use 32 parallel workers. The maintenance account must install
toolchain dependencies before the runner starts; jobs verify them with
`.github/actions/common/setup-dependencies/check-dependencies.sh` and do not use
sudo. GitHub-hosted builds continue to install their dependencies. The pinned
shared toolchain includes the Linux GCC stage2 installation race fix validated
by post-commit.

Incoming patch builds need an isolated, disposable execution environment. A
repository-scoped post-commit runner cannot pick up pre-commit jobs merely
because its labels match. If both services use one physical machine, keep
registrations and workspaces separate and budget their combined CPU and memory.
Do not add concurrent build capacity until the host's running jobs and resource
limits have been checked.

The code cannot register runners. RISE must provide the build runner above and
complete a workflow before production ownership can be claimed.

## Isolated Pilot on One Host

`ops/precommit-runner/Containerfile` builds an unprivileged runner image with
preinstalled dependencies and a checksum-pinned GitHub runner. Build it with
the repository root as context. The maintenance account installs rootless
Podman and creates `rise-precommit-ci`, separate from the post-commit account.
On 07, the pre-commit user slice is limited to 20 CPUs and 80 GiB; the container
uses at most 76 GiB. Post-commit retains its 20 CPU / 96 GiB limits.

The supplied `rise-precommit-pilot.service` is a **user** service. It starts one
container with its own disposable workspace, a separate network namespace,
no added capabilities, no sudo, and no host engine socket. Only the diagnostic
log directory is mounted from the host. Retain those logs after each job.
Update the image tag in the unit when rebuilding the image.

An operator creates a repository-scoped JIT configuration through the GitHub
runner API and supplies the encoded configuration as a Podman secret named
`runner-jit-config`. Its container UID/GID is 1001 and mode is 0400. Never put a
PAT, GitHub App private key, or registration API credential in the image or
job environment. The pilot uses only the `rise-precommit-pilot-07` custom label
until the workflow revision and credentials have been validated.

Start the unit only after creating a fresh JIT configuration. It does not
restart or start at boot: each configuration accepts one job, and a new
configuration/container is required for the next job. The container is removed
on exit. This is pilot provisioning, not an automatic queue controller.

This container separates pre-commit from post-commit and later jobs. It does
not isolate individual steps within a job. Before enabling unattended patch
processing, review credentials exposed to build/report steps and keep privileged
reporting credentials in separate trusted jobs.

## Bootstrap

1. Merge and publish the RISE toolchain submodule commit first.
2. Merge post-commit migration changes and wait for a valid RISE baseline issue
   and baseline artifacts.
3. Configure `RISE_CI_READ_TOKEN` in this repository.
4. Configure `PATCHWORK_CHECK_USERNAME` for the RISE Patchwork account and
   leave `PATCHWORK_REPORTING_ENABLED` unset or set it to `false`.
5. Run a workflow_dispatch or staging pre-commit job against a real Patchwork
   patch and inspect the generated RISE issue, artifact downloads, and skipped
   Patchwork log messages.

## Cutover

1. Confirm hosted polling succeeds and an isolated build runner is online for
   the pre-commit repository.
2. Confirm `PATCHWORK_API`, `RISE_CI_READ_TOKEN`, and `GIST_TOKEN` are RISE
   service-account credentials.
3. Confirm generated issues link to `riseproject-dev/gcc-precommit-ci` and
   baseline links point to `riseproject-dev/gcc-postcommit-ci`.
4. Set `PATCHWORK_REPORTING_ENABLED=true`.
5. Process one real patch and verify the Patchwork check target URL points to a
   RISE pre-commit issue or Actions run.
6. Disable legacy schedules only after the RISE shadow and posting runs are
   verified.

Before enabling schedules, update the repository description, make the RISE
repository the local `origin`, verify the maintainer team and rulesets, and
export/recreate labels, environments, Actions settings, webhooks, Apps, deploy
keys, and runner registrations. Git history alone does not transfer this state.

## Governance Handoff

This repository does not currently contain a top-level license file. Before the
RISE repository is presented as the authoritative project, confirm the code's
provenance and redistribution terms with the former maintainers and add the
approved license; changing repository URLs does not itself transfer copyright.

Add `CODEOWNERS` only after the exact RISE maintainer team slug is confirmed,
and grant ownership to that team rather than to an individual account. Record
the primary and backup service owners, incident contact, and token-rotation
owner in the RISE operations system.

## Rollback

Set `PATCHWORK_REPORTING_ENABLED=false` to stop
Patchwork writes while keeping patch fetch, build, and test artifacts running.
If baseline reads fail, restore service by fixing `RISE_CI_READ_TOKEN` or by
pausing pre-commit schedules until a valid RISE post-commit baseline is
available. Do not re-enable personal repository fallbacks.

## GCC Release Policy

Pre-commit compares patches against the RISE post-commit baseline and does not
schedule release-branch testing directly. The older `14` release line is retired
from active CI configuration, while the post-commit baseline service now carries
the maintained `15` and `16` release conventions.
