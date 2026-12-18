# Pre-commit runners on the GCC build farm

Hosts 05 through 11 each run one rootless Podman worker. Each registration
is named after its host, for example `rise-precommit-regression-05`.
Every worker accepts the shared build label `rise-precommit-regression-07`.
Only host 07 advertises `rise-precommit-loan-07` for the reservation in
`lend-runner-07.yaml`. Never target a reservation using the shared label.
The [post-commit setup](https://github.com/riseproject-dev/gcc-postcommit-ci/tree/main/ops/runner-loan)
describes the corresponding socket, service and two worker drop-ins.

Each listener accepts one job. Podman then removes its container and
workspace. Build jobs use read-only repository permissions and a separate
hosted job publishes their results.

## Worker capacity

The dedicated hosts have 48 logical CPUs and 184 GiB of RAM. Set
`CPUQuota=4800%` and `MemoryMax=128G` on the worker account's systemd
slice. The container allows 48 CPUs and 120 GiB. Use the same limits
for the borrowed worker on 01. Keep its exclusive slot lock in place.

Self-hosted compilation, tests and retries use `nproc`. Set the repository
variable `RISE_MAX_JOBS` to a smaller positive integer to cap parallelism
for new jobs, for example `32` to compare with earlier runs. Check the
“Select build and test parallelism” step to see the actual value.

## Install the worker launcher

Run these commands on the selected host from the reviewed pre-commit repository checkout.
The pilot account must already have its runner image, resource limits and
diagnostics directory. Install the Python host dependencies and enable its user
manager at boot.

```sh
sudo apt-get install python3-requests python3-jwt python3-cryptography
sudo loginctl enable-linger rise-precommit-ci
sudo install -D -m 0755 ops/precommit-runner/replenish.py /usr/local/lib/rise-precommit-jit/replenish.py
worker_home=$(getent passwd rise-precommit-ci | cut -d: -f6)
worker_uid=$(id -u rise-precommit-ci)
sudo -u rise-precommit-ci mkdir -p "$worker_home/.config/systemd/user"
sudo install -o rise-precommit-ci -g rise-precommit-ci -m 0644 ops/precommit-runner/rise-precommit-pilot.service "$worker_home/.config/systemd/user/rise-precommit-pilot.service"
sudo -Hu rise-precommit-ci env XDG_RUNTIME_DIR="/run/user/$worker_uid" systemctl --user daemon-reload
```

Set the two-digit slot on both units. On 05, for example, set
`RISE_PRECOMMIT_SLOT=05` in the controller's
`/etc/rise-precommit-jit/app.conf` and set `Environment=RISE_PRECOMMIT_SLOT=05`
under `[Service]` in a user-unit drop-in for `rise-precommit-pilot.service`.
Reload the user manager after installing the drop-in. Host 07 uses the defaults.

## Start one worker from the operator machine

This one-off worker takes normal builds only. The loan label requires the
host broker and the automated launcher. For a controlled rollout, use
the operator's existing GitHub login to issue a JIT for this repository and
stream it to the host. Each additional build job needs a new listener. Run
with a verified SSH host key for 07 and a drained pre-commit worker slot.
If switching back from automatic replenishment, first stop the timer and wait
for any active replenishment invocation and worker job to finish. This keeps
the operator and the timer from requesting the same registration.

```bash
set -o pipefail
printf '%s\n' '{"name":"rise-precommit-regression-07","runner_group_id":1,"labels":["self-hosted","Linux","X64","rise-precommit-regression-07"],"work_folder":"/srv/work"}' |
  gh api --method POST repos/riseproject-dev/gcc-precommit-ci/actions/runners/generate-jitconfig --input - --jq .encoded_jit_config |
  ssh -o ForwardAgent=no -o StrictHostKeyChecking=yes jiawei@rise-gcc-ci-07.di.riseproject.dev \
    'cd /tmp && sudo -nHu rise-precommit-ci /usr/bin/python3 /usr/local/lib/rise-precommit-jit/replenish.py --stdin'
```

## Keep the worker available automatically

Use a dedicated RISE GitHub App installed only on `gcc-precommit-ci` with
repository Administration write access, the scope required by GitHub's
repository runner registration API. A system timer checks the local worker
once a minute. When the worker is stopped, the controller authenticates with
the App, requests a short-lived installation token scoped to this repository,
and creates a new JIT registration. Only the JIT enters the worker container.

Store the App's private key in `/etc/rise-precommit-jit/app-key.pem`, owned by
root with mode 0600. Store `GITHUB_APP_ID=<app ID>` in
`/etc/rise-precommit-jit/app.conf`. Systemd makes the key available to the
controller through `LoadCredential`. The next invocation reads any rotated key.
The installation ID is looked up using the repository URL.

```sh
sudo install -m 0644 ops/precommit-runner/rise-precommit-jit.service ops/precommit-runner/rise-precommit-jit.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rise-precommit-jit.timer
sudo systemctl start rise-precommit-jit.service
journalctl -u rise-precommit-jit.service -n 30
```

To drain the slot, disable the replenishment timer and allow a running build
to finish. If the listener is online and idle, stop the worker user unit during
the maintenance window. Each timer invocation checks the worker service and
container before renewing. It removes an offline, idle registration only when
both its name and routing label match this controller. Busy or online
registrations are left to finish. GitHub API and host errors appear in the
service journal and the timer retries. Check repository runner status with
`gh api repos/riseproject-dev/gcc-precommit-ci/actions/runners`.
