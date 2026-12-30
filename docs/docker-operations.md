# Docker operations

Viberr ships four long-running containers: `app`, `postgres`, `runner`, and `worker`.
Codex and Claude Code use subscriptions; OpenCode uses external Ollama that the
operator provides. The stack never starts Ollama or downloads models.

All Python, Git, agent, test, browser and recovery processes run in Docker. Host
activity is explicit Docker/Compose orchestration and source/configuration edits.
No host checkout/home/credential mounts, Docker socket, privileged containers,
host namespaces, or automatic production deployment are supported.

## Fresh installation

Keep the browser UI on a trusted private network or behind an authenticated
proxy. The web port defaults to `127.0.0.1:7777`. Use Docker Engine and
Docker Compose from the root of a checkout with fresh private volumes.

```sh
cp .env.example .env
bash run.sh --build
```

`run.sh` builds the application, trusted runner, worker toolchain and pinned browser
layer, inspects both actual runtime image IDs, and starts the complete stack.
Use the same command to build new images after a source or deployment configuration
change. For an existing installation, follow the [upgrade procedure](#drain-backup-and-upgrade).
Direct Compose startup requires a built worker base and matching actual
`VIBERR_RUNNER_IMAGE_ID` and `VIBERR_WORKER_IMAGE_ID` values for the images
being started. Use `docker compose down` to stop the stack and keep its volumes.

App startup initializes private named credential volumes without replacing saved
values, waits for PostgreSQL, migrates, and provisions the configured dedicated
runner identity. It then supervises the web server and PostgreSQL import
scheduler. Processing is disabled by default. Create an administrator only
if you need Django admin at `/admin/`.

```sh
docker compose run --rm app python manage.py createsuperuser
```

Open **Dashboard** at `http://127.0.0.1:7777/` and follow
[Confirm GitHub discovery](../README.md#confirm-github-discovery). Use **Menu**
for navigation on a phone. The Dashboard summarizes stored
runner state, account readings and confirmed GitHub publications. The 24-hour,
7-day and 30-day periods use the first saved confirmation for each upstream
GitHub object. This is when Viberr recorded the confirmation. GitHub may have
accepted the write earlier. If the evidence needed to date a known PR opening is unavailable, the
Dashboard flags the gap. Private results are available in History.
See the [desktop Dashboard](screenshots/shared-13/mixed-dashboard-desktop.png) and
[phone Dashboard](screenshots/shared-13/mixed-dashboard-phone.png) with sample data.

Open **Activity** to see the current attempt, its saved selection reason and
its pinned stage connections. The eligibility panel lists profiles by priority
and shows the ordinary turn order. For each queued workflow, it shows missing
access, a subscription reserve, stale or missing readings, or an active weekly
drain. A closed schedule shows its next opening. A reported reset shows when a
reserve reading may change. Use **Queue** for item-specific holds and to see all
workflows when the eligibility panel reaches its display limit.

Open **History** to check the profile, selection reason and stage connections
saved with an earlier attempt. Older attempts may lack selection or connection
evidence. **Health** shows the latest saved decision, its configuration and
freshness, and worker storage. **Dashboard** links to attempts with failed checks
or uncertain GitHub publication. Use the original attempt to reconcile an
uncertain publication. Refreshing these views reads stored data.

The synthetic previews show [mixed profiles on desktop](screenshots/shared-13/mixed-health-desktop.png),
[eligibility on a phone](screenshots/shared-13/mixed-activity-phone.png),
[a failed check](screenshots/shared-13/failure-dashboard-phone.png),
[an uncertain publication](screenshots/shared-13/uncertain-dashboard-desktop.png) and
[the saved selection in History](screenshots/shared-13/mixed-history-desktop.png).

Open **Projects** at `/projects/` to add repositories and
use the project rows to pause or resume monitoring, review the last successful
sync and see which GitHub writes the project permits. Open a project by name
to edit settings, inspect effective runner settings or review its deletion.
Follow a pending count into Queue for the task-specific reason. A runner wait
links to **Activity** when the slot is occupied, **Code Runners** when no
runner is enabled, and **Health** for other runner waits. Configure GitHub
discovery independently of [Code Runners](runner-settings.md). **Sync GitHub
now** queues a durable import and shows its result in **Queue** at `/queue/`.
[Sync intervals and retry rules](github-work-selection.md#synchronization).

### Queue readiness

Use the **Readiness** filter to find Awaiting triage, Waiting, Needs input,
Skipped, Stale, Ignored or Ready items. A row shows its current reason.
Open **Readiness details** for current blockers, linked prerequisites from
the saved assessment, questions and recent decisions. **Waiting** can indicate
a prerequisite that still needs a verified merge. A **Ready** issue can face a temporary
runner wait. The **Project setup** notice links to Projects when setup needs
attention.

Edits make a prior assessment **Stale**. Open the row’s details and choose
**Reset** to return that issue to Awaiting triage. **Reset stale issues (N)**
shows the count and lets you confirm the scope. The scope is the selected
project or **All projects**. It includes stale queued issues across pages,
even when search or other filters hide some of those rows. Issues that changed
after the page loaded are skipped. The next authorized triage pass uses the
latest GitHub text. Reset leaves existing holds, eligibility rules and backfill
settings in effect.

**Ignore** locally excludes an issue across GitHub edits, closure and reopening.
**Restore** puts an open issue back in Awaiting triage. Questions and decisions
stay private to Viberr.

Open an attempt from Queue, Activity, Findings or History to review its saved
evidence. The return link keeps the source view's filters and page. Queue return links
omit unusually long searches and restart at page 1. From
Dashboard, open the contribution title to see its attempt and retained
publication evidence. Projects, Queue and History reflow into labeled rows
on narrow screens.

In **Projects**, choose **Private**, confirm an approved Code Runner and enable
**Fix issues** with supported checks. In **Contribute**, leave **Open and
maintain Viberr PRs** off for private fixes. In **History**, open a **Fixed
privately** attempt to see the saved candidate and trusted check results.
Text diffs appear redacted in the attempt and follow context and plan
retention. The attempt reports when a diff is expired, withheld, oversized,
binary or unavailable. Use the code area's scrollbars to inspect long lines.
See the synthetic [desktop History](screenshots/shared-09/history-desktop.png)
and [private fix on a phone](screenshots/shared-09/private-fix-phone.png).

### Inspect and publish a retained private fix

In **History**, open **View private result** on a **Fixed privately** attempt.
When the complete candidate was retained, enter the installation's
`VIBERR_API_TOKEN` under **Retained candidate** and choose **Download bundle**.
Open the app over HTTPS for remote access or use `http://127.0.0.1:7777/` on the
Docker host. The browser sends the token in an authorization header for one action,
clears the field and checks the SHA-256 digest before saving the download.
Ordinary History remains accessible without entering the token.

The Git bundle preserves the exact candidate commit chain and includes binary
changes. It can contain sensitive project contents. Store it in a private location
and remove local copies when you finish. A bundle larger than 700 KiB is
unavailable for retention. A candidate without verifiable evidence or withheld
under the private-evidence rules may also have only a redacted preview.
The bundle expires with the attempt's context and plan retention window. An
expired or unavailable candidate cannot be requested for publication.

Inspect the download in a disposable Docker tools container with networking
disabled, a read-only filesystem and a bounded `/tmp` tmpfs. Copy the candidate
bundle and a trusted local bundle containing the exact **Base commit** into a
private named volume and attach it read-only at `/input`. The candidate bundle
contains objects relative to that base. In the container, substitute the base
and candidate commits shown in History and the name of the downloaded bundle.

```sh
set -eu
base="BASE_COMMIT_FROM_HISTORY"
candidate="CANDIDATE_COMMIT_FROM_HISTORY"
bundle="/input/DOWNLOADED_FILENAME"
git init --bare /tmp/inspect.git
cd /tmp/inspect.git
git fetch --no-tags /input/base.bundle 'refs/heads/*:refs/heads/base/*'
git bundle verify "$bundle"
git fetch --no-tags "$bundle" HEAD:refs/heads/candidate
test "$(git rev-parse refs/heads/candidate)" = "$candidate"
git merge-base --is-ancestor "$base" "$candidate"
git --no-pager log --format=fuller "$base..$candidate"
git --no-pager diff --no-ext-diff --no-textconv --binary "$base" "$candidate"
```

Inspect the saved changes and trusted checks. To authorize delivery, enable
**Contribute** and **Open and maintain Viberr PRs** for the project with an
approved publication credential and a Code Runner that can perform
independent review. Refresh the private attempt to see its current eligibility.
Configuring project access alone does not start publication. Enter the operator
token again and choose **Request PR** to queue the exact retained candidate for
fresh validation and independent review. The app rechecks access, repository,
base, issue and PR capacity for the request. If a check blocks the request,
History shows the current wait or unavailable state after refresh.

The original attempt keeps its **Fixed privately** result. It shows **PR
requested** once queued, with a link to the publication attempt after a runner
claims it. If the request outcome is uncertain, refresh the original attempt
before trying again. Use the linked attempt and the [recovery procedure](runner-recovery.md)
to reconcile an uncertain external write. A human reviews and merges the PR.

### Build downloads

In **Projects → Advanced settings**, choose **Automatic** for **Checks**. In
**Build outputs**, enter up to three exact package paths, one per line. Use a
`scratch/` or `source/` path such as `scratch/app-unsigned.apk` or
`source/dist/site.zip`. Leave the list blank to keep retention off.

The accepted Automatic checks determine what gets built. Only paths already
declared as ZIP evidence (`kind: zip`) or file evidence with the ZIP
header prefix (`kind: file`, `prefix: 504b0304`) are eligible. Viberr can
retain fresh, verified packages that match those paths after successful
independent checks, up to 64 MiB per run. Use unsigned APK, AAB and JAR
packages or WHL and ZIP packages. Signed debug APKs are withheld. Keep
signing material, secrets and caches out of packages.

Retention requires a configured operator API token (`VIBERR_API_TOKEN`).
The worker stages eligible packages for up to one hour. The runner can
upload while it holds the active claim and project approval, within one
hour of the saved independent validation receipt and before the package's
retention deadline.

When a retained package is available, **History → Build outputs** shows its
filename, size, SHA-256, tested commit, verification result and expiry.
Open the app over HTTPS or at a loopback address and enter the token to download.
The browser verifies the byte length and SHA-256 before saving.

The app stores a package under the context and plan retention policy. Its
deadline runs from the saved independent validation receipt and is capped
by the shorter of the retention periods at claim and at upload. A later
reduction permanently shortens the stored deadline. Downloads stop at the
deadline even if cleanup is still pending.

Ordinary workspace cleanup leaves an eligible retained package available.
A replacement workspace or newer validation supersedes the earlier package
and makes it unavailable, as does context and plan cleanup. Clear a path or
revoke project access to stop the corresponding downloads immediately.

## Two-issue trial

Run the bootstrap rehearsal against a fresh disposable four-container
installation. The controlled GitHub API and synthetic provider responses use a
fixture repository beginning with only `PLAN.md`.

```sh
bash deploy/docker/checks.sh trial-rehearsal
```

The check output directory contains `trial-rehearsal.json` and a `browser/`
directory with Queue and History screenshots. Set `VIBERR_CHECK_OUTPUT` to
choose a fresh directory.

The rehearsal checks repeated discovery, backfill, triage, scoped execution,
Automatic checks, independent review and publication recovery. It downloads the
saved private candidate using the operator API and verifies the bundle against
an independent base checkout. The mode change alone starts no new attempt.
Repeated explicit requests create one publication attempt, which revalidates and
reviews the exact retained commit. The second issue waits through the private fix
and any unmerged PR. A simulated human merge into the base releases it. The first
candidate's checks run without existing GitHub CI. Any workflow it adds can
serve later changes once a human merges it and it has been approved on the base.

Both protocol suites read the same tab-separated `protocol/vectors.txt` file.
During a real trial, an unclassified file format can block review even after
Automatic checks pass. Inspect the changed paths and configure the affected
paths for the appropriate web or native review in the project factory settings,
with matching visual evidence for those requirements.

The following procedure applies to a real project only with separate
authorization for the installation, provider execution and GitHub writes.

1. Keep processing disabled. Request maintenance drain and wait for confirmed
   idle using the [drain procedure](#drain-backup-and-upgrade). Verify the
   current worker boot and get acceptance for the selected provider, account
   and models. Confirm source access, schedule and subscription reserves.
   [Qualification and readiness](#qualification-and-readiness).
2. Keep the drain in place. Set `VIBERR_TRIAL_SCOPE=99:1001,1002` in the
   installation's `.env` or equivalent Compose environment and recreate the
   app service using that environment. Substitute the verified repository ID
   and the two distinct GitHub issue IDs. Run discovery twice and confirm the
   expected issues appear once each. Use **Ignore** for preexisting #3 through #16 before
   enabling **Backfill issues**. Select **Automatic** checks, enable **Fix
   issues** and **Require independent review**, and approve only the intended
   Code Runner. Confirm that only the selected pair can enter triage and that
   unrelated work, including new arrivals and manual tasks, is outside
   execution scope.
   [Scope and eligibility rules](github-work-selection.md#two-issue-trial-scope).
3. With publication separately authorized, use **Contribute** and approve the
   GitHub connection selected for publication. Allow only **Open and maintain Viberr pull
   requests** and set **Open pull request limit** to one. Keep review posting
   and issue filing off. After confirming scope and readiness, enable the
   authorized runner and release the drain. Inspect #1's source changes,
   check results, independent review and PR description. For a first PR
   with no trusted CI on the base, record that CI is absent along with the
   worker check results. Humans decide whether to merge each PR. Verify #2
   waits for #1's merge into the configured base and then builds from that base.
4. When the trial ends, disable processing and restore the drain. Record
   commits, checks, usage, waits, screenshots and any uncertain writes. Use
   the original attempt for recovery before any retry. Keep other work on hold
   until authorized to expand scope. Clear the setting and recreate the app
   only after reconciling the trial and while processing is still disabled.
   [Runner recovery](runner-recovery.md).

Use a later eligible pair with trusted CI already on its base and the explicit
dependency directive, or a separately authorized acceptance project, for the
[formal release observer](factory-acceptance.md#freeze-two-actual-source-tasks).

## Python dependency pins

The application installs the exact Python 3.12 runtime closure in
`requirements.txt`. The worker binds the original bytes of this file to the
registered validation profile. Candidate changes to those bytes require a
verified setup artifact before the offline validation checks can run.

The worker and tools image install the additional trusted check dependencies
from `viberr_executor/validation-requirements.txt`. The validation recipe
selects the image's Black, Ruff, mypy and Django plugin. Application checks use
the baseline runtime environment or a verified candidate environment. The
tools and offline distribution job also use the build dependencies in
`requirements-dev.txt`.

Each lock lists its own complete dependency graph. The validation input constrains
shared packages to the application lock. Development uses both earlier locks as
constraints. This gives pip and Dependabot the same versions for shared packages
such as Django without bringing validation tools into the application.

Edit the matching `.in` file to change a direct pin. From the checkout, regenerate
the three locks with the Docker resolver and review the exported files before
copying them into the checkout.

```sh
pins=$(mktemp -d)
docker build --no-cache --target dependency-pins --output "type=local,dest=$pins" .
cp "$pins/requirements.txt" requirements.txt
cp "$pins/viberr_executor/validation-requirements.txt" viberr_executor/validation-requirements.txt
cp "$pins/requirements-dev.txt" requirements-dev.txt
```

This command may refresh transitive pins. For a targeted transitive-only update,
edit its lock entry directly and check that the package still satisfies the
dependency graph. `bash test.sh` builds the tools image, resolves the declared
dependency sets offline from the downloaded pinned wheels, and rejects missing,
extra or incompatible pins. The Docker images also install those wheels with
network access disabled. The boundary checks exercise exact baseline binding,
credential-free dependency setup and rejection of candidate tool overrides.

## Supplied build plans

The compact worker can prepare and run a supplied build plan through its
authenticated operation API. This path is for controlled acceptance and
runner integration. Use a qualified disposable worker with matching runner and
worker images. Both supplied plans and plans discovered by the **Automatic**
project checks option use the same pinned setup and offline validation phases.
A plan is a versioned JSON object with the following fields.

| Field | Contents |
| --- | --- |
| `schema_version` | `1` for the supplied command contract, or `2` with required output evidence |
| `locks` | Source-relative `path` and SHA-256 `sha256` for each required lock or manifest |
| `packages` | `name`, resolved `version`, approved HTTPS `url`, `sha256` and byte `size`, `format`, installation `target` and `strip_components`. Version 2 also accepts an exact `sha512` digest. |
| `checks` | Ordered commands with source-relative `cwd` and an `argv` list. `${SOURCE}`, `${TOOLS}` and `${SCRATCH}` resolve to the disposable source, tools and scratch directories. Version 2 also requires an `evidence` list for each command. |

Version 2 names exact output paths under `source/` or `scratch/` in the
disposable validation directory. Each command must produce fresh evidence in
a regular file without links. The plan must include a JUnit report and may
name up to 32 distinct output paths. A JUnit check starts with a canonical
`${TOOLS}/` executable path and selects the test runner's test mode explicitly.
The worker requires a native Linux executable installed from the verified
packages and checks its path for links. Repository scripts can produce lint or
build artifacts in separate checks. The worker supports four evidence types.

For interpreter-driven checks, use an explicit test mode such as `--test` or
start with a harness entrypoint in the pinned tool tree. The worker rejects
common inline execution options and candidate or generated files used as the
leading operand.

| Kind | Required output |
| --- | --- |
| `junit` | A JUnit XML report with named test cases, at least one executed test and zero failures or errors |
| `lint` | A lint XML `<issues>` report with zero issues |
| `file` | A nonempty build artifact with an optional hexadecimal `prefix` |
| `zip` | A ZIP with nonempty `required_entries` and optional hexadecimal `entry_prefixes` keyed by ZIP member name |

For example, a debug APK can require `AndroidManifest.xml`, `classes.dex`,
resources and a signature member. Entry prefixes can verify the compiled
manifest and DEX formats. Reports are capped at 2 MiB per file and artifacts at
128 MiB per file. The worker bounds archive entries and expanded data separately.
It checks that each path is absent before its command, stops the command's
descendants, verifies the original source files and inspects the output with
image-owned code. The worker rejects evidence that duplicates any original
source file. The receipt records the commands and observed outputs. Reviewers
assess whether the frozen command and test code exercise the required behavior.

List committed test suite files as plan inputs. Reserve the `${TOOLS}/` path
roots used by the harness and its supporting files for packages in the frozen
proposal. Candidate dependency locks resolve into separate locations.
Each JUnit check starts with the original source tree. Earlier checks must write
generated dependencies, caches and outputs under `${SCRATCH}`.

`bash deploy/docker/checks.sh boundary` includes an offline worker subprocess
check under the task UID. It exercises real fixture tests and checks that
fabricated evidence, tool replacement and source changes or additions are
rejected. The output is recorded in `automatic-subprocess-tests.log`.

Automatic intake freezes the checks and records discovery inputs from the pinned
base. The runner also scans the candidate for conventional lock and dependency
manifest paths, including paths omitted during intake. Ordinary build configuration
listed at intake can be hashed as a verification input when it consumes separate
dependency locks. A changed or new dependency input needs an exact resolution
before setup. Dependent files that the runner cannot verify put the attempt in
**Waiting** with the path to resolve.

A generic `.lock.json` input uses `schema_version` 1 and `artifacts` containing
the exact package pins consumed by the offline build. Each additional dependency
input needs its own supported resolution. The worker plan records
the resulting pins, and the candidate source digest binds discovered input bytes
along with the required paths recorded at intake.

The npm v3 adapter supports exact direct registry packages declared in
`dependencies` and `devDependencies`. The lock must contain the same declarations
and exactly those installed package entries. Version ranges, aliases, transitive
graphs, workspaces, bundled, optional and peer dependencies put the attempt in
**Waiting**. The separate package manifest uses `schema_version` 1, `inputs`
containing `path` and `sha256` for each `package.json` and its lock, and `packages`
containing precisely their locked npm artifact pins. The runner checks the pinned
registry URL, name, version and lock integrity. The worker verifies the mandatory
SHA-256 and any lock-derived SHA-512 on both newly downloaded and cached bytes.
Run offline locked installation during verification to check the package manager's
resolution.

For plan-only bases, intake can anticipate the first candidate's input paths and
checks and issue `tool_requests` with tool IDs and exact releases. The qualified
worker prepares them in a credential-free setup slot. The resolver uses reviewed
release metadata or verifies Go and Node distributions against their approved
publishers. It downloads through a scoped package grant and materializes verified
archives to check the required native JUnit executables. The runner requires a
sealed receipt on the pinned worker boot before accepting intake and opening the
implementation branch. Intake can also use exact tool pins in a committed artifact
lock.

The reviewed Android bundle covers Gradle 7.0.2, Android API 23, signing tools
and a fixed Maven closure. Request its compatible Corretto release separately.
Use a Node release for a JavaScript companion. Other Android SDK and plugin
versions require approved package metadata and a supported offline layout.
Unsupported releases, absent launchers and publisher failures put the attempt
in **Waiting** before editing. Candidate dependency changes still need supported
exact locks. The credential-free worker reuses verified tool bytes in the
builder checkpoint and fresh independent checks.

Use `viberr_runner.dynamic_build.DynamicBuild` with the existing executor
client. Supply the exact worker source archive and a unique operation ID for
each phase. `deadline` is the same timezone-aware ISO string accepted by the
worker manifest. Submit a new setup when the source, locks, package pins or
check plan change.

```python
build = DynamicBuild(client)
build.prepare_setup(run_id, source, plan, operation_id=setup_id, deadline=deadline)
client.start(setup_id)
# Poll client.status(setup_id) for a completed, successful setup before validation.
build.prepare_validation(
    run_id, source, plan, setup_operation_id=setup_id,
    operation_id=validation_id, deadline=deadline,
)
client.start(validation_id)
```

Both phases use the normal `status`, `logs`, `stop` and termination receipt
operations. A successful setup has a clean terminal exit and
`result.dynamic_build` with the plan digest and newly downloaded package bytes.
A waiting result carries a bounded `result.wait_reason`. A failed offline
command produces exit status `1`. The worker confirms cleanup and source
integrity independently of command output. Keep the setup record until its
validation has finished. A new worker boot requires a new setup operation.

Version 2 validation can be prepared alongside its matching setup operation.
The worker requires a successful sealed setup receipt before it starts
validation. In terminal operation status, `result.automatic_checks` binds the
source and plan digests to a bounded inventory of verified package pins and
individual commands, return codes and evidence. The worker includes test and
lint counts and output digests when available.

Setup runs the image's downloader as the task UID. The runner permits only the
approved artifact hosts referenced by that plan during its active setup grant.
The downloader checks the approved paths and verifies the declared bytes.
Validation stages read-only verified inputs and expands tools in the 2 GiB
worker workspace. In version 2, the worker seals the tool tree before launching
checks in the writable workspace. Validation receives no connection, database
or provider credential. Reusing downloads leaves the existing source archive,
command and slot limits in force. The worker discards the build workspace
after the operation. Selected, verified packages can be retained separately
for [build downloads](#build-downloads).

Downloads pass through the runner's HTTPS tunnel. The worker keeps the cache
under `/control/build-cache` and never serializes its blobs through the app or
operation API. It retains up to 2 GiB and 1,024 immutable blobs, rehashes each
reused blob and reclaims the oldest entries outside the current plan as needed.
Root confirms all newly downloaded blobs and task cleanup before publishing
them. Startup discards pending files and published generations whose setup
receipt was never sealed successfully. Verified downloads from earlier boots
can seed a fresh setup. The existing quiesced worker-control backup includes
the cache. Restoring the stack retires that worker's control state and its
cache with the prior authority.

Offline validation allows 512 file descriptors per process. Gradle's Android
build could not start at 128 descriptors and AAPT2 could not start at 256.
At 384 the fixture completed the standalone signed build. The 512 ceiling leaves
headroom for the remaining offline tools. Other fixed recipes still use 128.

Run the Automatic Android and Node bootstrap and the supplied Android and Go
plans in a fresh check project. The Automatic case starts from a commit with
only `PLAN.md`. Controlled Sol replies exercise the ordinary intake and builder
lifecycle. The qualified worker resolves tool releases before editing and runs
the frozen checks offline against the same committed candidate in the builder
and independent phases. This check covers compilation, tests, lint and debug
APK packaging. See the [trial fixtures](../deploy/docker/trial_builds/README.md).

```sh
bash deploy/docker/checks.sh trial-builds
bash deploy/docker/checks.sh trial-builds --candidate /path/to/checkout --commit FULL_COMMIT_SHA
```

The first command uses the current worktree. The exact candidate form builds
its images and reads its fixtures from the exported commit. The check output
directory contains `source.json`, `qualification.json`, `trial-builds.json`
and `trial-builds.log`. The separate `environment-intake.json` records
ordinary Automatic intake, a bounded setup correction and independent checks
for two releases of a public npm CLI on the same worker. The build record
measures time, downloaded package bytes, and sampled peaks for worker cgroup
memory and workspace tmpfs usage
during each phase. Memory includes the worker process and its cgroup file
cache. Resource peaks are samples taken about every 250 ms while the task
is running, with a final sample before cleanup.

## Troubleshooting

| Symptom | Where to check |
| --- | --- |
| Dashboard fails to load | Run `docker compose ps` and inspect `docker compose logs --tail=100 app postgres`. Check the bind address, port, PostgreSQL readiness and startup migrations. |
| Dashboard loads but discovery, PR observations or login cleanup stop progressing | Check the scheduler section below and the logs for the affected workload. |
| GitHub sync is skipped or fails | In **Queue**, read the last sync result. Verify **Monitored**, the workflow switches and the import connection in **Settings**. Use **Connections → Test connection** to check repository metadata. Check repository permissions and retry after any displayed provider backoff. [GitHub setup](connections.md#github) |
| Work is queued and waiting | Follow the wait link from **Queue**. Check processing controls, schedule, project access and required model rows, then check **Activity** for allowance and **Health** for current worker evidence. [Runner settings](runner-settings.md) |
| Provider cannot connect | Check the selected subscription's **Manage** page or test the installed model list on the saved Ollama connection. Check that the runner has preflight access and the worker has recent qualification. [Connections](connections.md) |
| Connection capacity is near the limit or full | In **Health**, check the observation and cleanup times. Check runner maintenance logs and completion acknowledgements. Keep pending connection records and replay receipts in place. [Runner recovery](runner-recovery.md) |
| Connection recovery is blocked | Reconcile the original worker operation and verify any subscription login return before releasing its fence. After a worker restart, check its current boot qualification. [Runner recovery](runner-recovery.md) |
| Worker qualification is unavailable or required | Check `docker compose ps` and `docker compose logs --tail=100 worker runner`. Follow the current boot qualification procedure before allowing dispatch. [Qualification and readiness](#qualification-and-readiness) |
| Scheduler progress is retrying, stale or unknown | Check `docker compose logs --tail=100 app postgres` and database readiness. Compare each workload’s last progress and completion time. A recent idle observation means the workload is responsive and waiting. |
| Interrupted attempt or uncertain GitHub publication | Open the saved attempt from **Activity** or **History** and reconcile the original operation before retrying. [Runner recovery](runner-recovery.md) |

**Health** and **Activity** show the most recent saved observations. Capacity is
near its limit at 90% used. A runner observation becomes stale after the longer
of three minutes or three configured polling intervals. Reports can age during
an active attempt. Watch the attempt and its heartbeat in **Activity** while
it runs.

Use **System → Logs** for redacted application events such as discovery
failures. Runner process output is available separately through Docker.
[Log contents and retention](system-logs.md).

### Scheduler progress

The app reports readiness through `/health/` when Gunicorn can serve requests
and PostgreSQL answers a query. A scheduler can retry while the Docker app
still reports healthy. After a database outage, the web probe resumes on a
successful query and each scheduler retries on its own.

Run `docker compose logs --tail=100 app` for restart messages. The app retries
each workload after 1 second, doubling the delay up to 30 seconds. A workload
with no progress for 3 minutes is restarted. Login cleanup uses a 30-second
deadline. Import lease renewals are independent of the progress deadline.
Durable leases and retry timestamps continue to control when interrupted work
can next be claimed. A publication observation uses the existing read lease.
Login cleanup retries the same runner disconnect cutoff after an uncertain
response.

The app's local progress files are
`/tmp/viberr-scheduler-imports.json`,
`/tmp/viberr-scheduler-publications.json`, and
`/tmp/viberr-scheduler-login_cleanup.json`. For example, inspect the import
report with `docker compose exec app cat /tmp/viberr-scheduler-imports.json`.
The timestamps are Unix seconds. `idle` indicates a completed pass and
`working` indicates a pass in progress. `retrying` follows a failed process
and `stale` indicates a progress timeout. Missing reports are expected before
the first pass. If a workload repeatedly stalls, inspect its GitHub connection,
runner connectivity or database logs before restarting the app. If the app
cannot confirm termination of an old scheduler process group, inspect the app
logs and restart the app to clear the group.

## Subscription login

In **Connections**, save a Codex or Claude Code subscription reference, open
**Manage**, and choose **Connect**. The authenticated runner serves the short-lived
authorization request while execution remains disabled. Complete the provider
authorization from the same Viberr browser session. See the
[Connections guide](connections.md#codex-and-claude-code).

For CLI recovery, expand **Subscription recovery in Docker** to find the
command for the connection's credential ID:

```sh
docker compose exec runner python -I -m viberr_executor.managed_login login codex --credential-id 12
docker compose exec runner python -I -m viberr_executor.managed_login login claude --credential-id 13
```

Open the displayed provider link. Complete Codex's device code in ChatGPT, or
enter Claude's full one-time authorization code at the Docker terminal prompt.
Claude recovery needs an interactive terminal. After CLI recovery from a Viberr
disconnect, use **Verify Docker login** in **Manage**. A fresh login for the
same subscription is required. No model API key is required.
If the login volume was lost and Docker recovery selected a different
account, create a new connection. Signing out locally preserves the account
association.

On upgrade or restore, use the stored-login check in **Manage** to verify a
legacy login that Viberr has yet to associate with a subscription. The runner
reads its existing login files without a provider request. Keep the connection
already associated with the subscription when sign-in reports a duplicate.
If several restored connections may share a subscription, use **Test connection**
or **Verify Docker login** on a connection with a stored login first. Once
Viberr confirms the duplicates, revoke the extra connections and verify the one
to keep.

The same command accepts `status` or `logout` instead of `login`. Stop or drain
active coding work before changing accounts; an execution lock prevents overlap.
If Docker identifies an existing connection for the subscription, use that
connection's ID. Local logout keeps this association. Permanent revocation in
Connections releases it.
The CLI's proxy grant expires when its owning login process exits. If a prior
CLI leaves a login process behind, recover or restart the isolated runner after
active work ends before retrying the CLI.
Only known authentication files are persisted in `runner-logins`, with separate
provider/credential directories. Tasks receive a selected copy in an ephemeral
home. After confirmed termination, refreshed login material is retained for the
next task. Credential files never become source or Git delivery artifacts. A
permanently revoked or deleted connection cannot be recovered through the UI.
The app retries runner cleanup for those connections, including during idle
operation. For manual cleanup, use `logout` with the original provider and
credential ID after active work ends.
The runner persists the disconnect before returning an acknowledgement. It
denies preparation and allowance checks using the old login after a restart,
while a stopped worker can return its original login during reconciliation.

Browser login uses the pinned Codex device command and Claude's fixed
authorization control requests. Review the vendor's consent screen before
authorizing Claude Code. Its login grant allows proxy access to the vendor
token exchange at `platform.claude.com`. The runner excludes the API host
from that grant. If the exchange cannot identify the account or issue
subscription credentials, the login fails and the previous login is kept.
The private proxy enforces destinations by host. The pinned CLI implements
the vendor authentication exchange. Short-lived challenges and one-time codes
stay outside
persistent records and application logs. Fixture tests exercise the bridge
without contacting either provider.

Select the saved login and model in **Code Runners**. Open each selected
connection, choose the provisioned runner under **Runner preflight**, and click
**Allow preflight**. The existing CLI can also provision those exact grants:

```sh
docker compose run --rm app python manage.py docker_bootstrap_runner docker-runner --credential-id 12 --credential-id 13
```

GitHub issue/read and repository/delivery grants remain separate. Saving login
metadata is not live authentication proof. Login expiry and subscription limits
block further prompts. Create reusable entries in **Token Budgets** and assign
them under **Code Runners → Token budgets**. The trusted runner requires fresh
weekly and five-hour readings for Codex and Claude subscriptions. For personal
Codex Pro, the runner can use a weekly reading alone when the same authenticated
response for the selected account confirms a healthy ordinary weekly allowance
and explicitly reports no secondary window. The runner needs a 0% five-hour
reserve and no five-hour drains. **Health** shows missing confirmation and
incompatible reserves. Each drain follows its own provider-reported reset time.
Ollama-only tasks run outside subscription checks.
[Token Budgets](runner-settings.md#token-budgets),
[OpenAI usage allowances](https://help.openai.com/en/articles/20001516-managing-usage-with-gpt-6-astra-in-chatgpt-and-codex).

## External Ollama for OpenCode

In **Connections**, choose **OpenCode** and enter your external Ollama origin,
for example `http://192.168.1.20:11434` or `https://ollama.example`. Open the
saved connection, click **Test connection**, then select the same connection
and an installed model in **Code Runners**. The app must reach the origin for
the check. The runner must reach the origin for execution. See the
[Connections guide](connections.md).

The endpoint is explicit operator configuration, never issue/repository input.
URL credentials, query strings, metadata addresses, internal service names and
arbitrary paths are rejected. A local relay permits inference/model inspection
for the selected model, blocks redirects and model-management requests, and
prevents OpenCode from selecting a cloud fallback. A missing server/model must be
reported without starting an Ollama service or downloading anything.

## Qualification and readiness

Drain active work before qualification. Start a fixed non-model witness, interrupt
the worker container, then qualify its new boot without making model calls.

```sh
export VIBERR_RUNNER_IMAGE_ID=$(docker inspect "$(docker compose ps -q runner)" --format '{{.Image}}')
export VIBERR_WORKER_IMAGE_ID=$(docker inspect "$(docker compose ps -q worker)" --format '{{.Image}}')
docker compose exec -T worker python -I -m viberr_executor.compact_worker restart-witness
docker compose kill -s SIGKILL worker
docker compose up -d --wait worker runner
qualification_project=$(docker inspect "$(docker compose ps -q runner)" --format '{{index .Config.Labels "com.docker.compose.project"}}')
runner_probe_ip=$(docker inspect "$(docker compose ps -q runner)" --format "{{(index .NetworkSettings.Networks \"${qualification_project}_worker-control\").IPAddress}}")
app_probe_ip=$(docker inspect "$(docker compose ps -q app)" --format "{{(index .NetworkSettings.Networks \"${qualification_project}_runner-api\").IPAddress}}")
postgres_probe_ip=$(docker inspect "$(docker compose ps -q postgres)" --format "{{(index .NetworkSettings.Networks \"${qualification_project}_database\").IPAddress}}")
qualification_targets="{\"runner\":\"$runner_probe_ip\",\"app\":\"$app_probe_ip\",\"postgres\":\"$postgres_probe_ip\"}"
docker compose exec -T -e "VIBERR_QUALIFICATION_TARGETS=$qualification_targets" runner python -I -m viberr_executor.compact_worker qualify
docker compose exec -T worker python -I -m viberr_executor.compact_worker qualify-roles
```

The actual container must match its registered read-only image and CPU, memory,
PID and workspace ceilings. Probes check task UID/capabilities, denial of trusted
state and control access, direct egress denial, detached-descendant termination,
cleanup between jobs, pause/resume, deadlines, cancellation and replay. The
interrupted witness must reconcile without a new execution or fabricated result.
Every worker restart invalidates its proof and needs a fresh interrupted witness.
Targets come from the current container networks; task DNS denial alone cannot
prove that application, database or runner administration traffic is blocked.
The model-free role probes qualify read-only intake for automatic issue fixes
on the current boot, including projects with factory mode disabled.

Native account/model probes run separately, only for eligible work with selected
credentials and grants. Factory fix preflight covers the approved fixes and
review connections on the same qualified boot. Live coding and delivery
acceptance requires the real selected accounts, models and designated
repository. Keep processing disabled until they pass. Never interpret
unverified quota as unlimited capacity.

The trusted runner owns controller state, persistent logins and scoped network
mediation. The worker owns execution control, coding CLIs, temporary PostgreSQL,
candidate apps and browsers. Worker limits cover all of those processes together.
Task UID 1000 and candidate app UID 10003 can reach only scoped mediation ports
3128/3130; administration on runner port 8792 requires distinct control tokens.
The agent can access its own selected subscription credentials. See the
[runtime contract](architecture.md).

### Keep generated files out of source exports

Run tools that accept output paths with `VIBERR_DEPENDENCY_DIR`,
`VIBERR_BUILD_DIR` or `VIBERR_VALIDATION_DIR`, as appropriate. The fixed
command-line validation checks run offline in disposable copies of the exact
committed source. Tests can run a local build that writes files relative to
its copy. The worker keeps `/work` read-only and fails validation if the copy
loses an original file or changes its contents or executable mode.

Make intended source edits in `/work`, including changes to lockfiles or
executable modes. New files there must be visible under both the base and
candidate Git ignore rules. An ignored addition rejects the candidate, and
edits and deletions of tracked files remain visible. Keep generated files,
local secret files and caches in disposable storage. Source archives retain
their 32 MiB limit. Source and disposable paths share the workspace ceiling,
and review tasks retain their smaller per-file limit. The worker discards
task directories after success, failure, cancellation and restart.

### Change the worker memory ceiling

`VIBERR_WORKER_MEMORY_LIMIT` sets the worker container memory ceiling. An unset
setting uses `8g` (8 GiB). Compose sets the memory and combined memory/swap limits
to the same size, which prevents swap use. The app and runner use the same value
when constructing and verifying registered worker profiles.

For an authorized change to 32 GiB, verify that the Docker host has enough RAM
for the worker, other services and at least 1 GiB of additional available memory
before the pressure probe. For nested Docker, also check available capacity in
the parent cgroup because the worker's host memory reading omits that restriction.
Drain the controller and wait for active runs to
finish using the drain commands below. Set `VIBERR_WORKER_MEMORY_LIMIT=32g` in the
installation's untracked `.env`. With the registered image IDs selected, run
`docker compose up -d --wait app worker runner` to apply the setting across those
containers. Compare the Docker inspection limits and worker cgroup values.

```sh
docker inspect "$(docker compose ps -q worker)" --format '{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}}'
docker compose exec -T worker cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.swap.max
```

At 32 GiB, Docker reports `34359738368` for both limits and the cgroup reports
`34359738368` and `0`. Requalify the new boot and roles while still drained.
Review saved execution policies before resuming, since their explicit memory
limits remain in force. A stricter policy blocks work when the worker cannot
enforce it. New policies default to the configured ceiling. Follow the account
and model acceptance procedure before resuming processing.

For rollback, remove the override and repeat the drain, recreate and qualification
procedure. At 8 GiB, Docker reports `8589934592` for both limits and the cgroup
reports `8589934592` and `0`.

## Development and CI

```sh
bash test.sh
bash test.sh work_queue.test_api
bash deploy/docker/checks.sh boundary
bash deploy/docker/checks.sh operations
```

Checks create uniquely named disposable Compose projects, refuse existing state,
clear deployment credential environment, use random loopback web ports, and
remove only their own containers/volumes on exit. They do not start paid agents
or modify the live stack. Logs and public evidence are exported to a fresh
`/tmp/viberr-check-*-reports` directory; `VIBERR_CHECK_OUTPUT` overrides it.

Disposable checks ignore the installation's worker memory setting. They verify
the unset 8 GiB default and a 32 GiB override through rendered Compose, Docker
inspection and cgroup reads without applying memory pressure. Qualification jobs
then use a dedicated 4 GiB ceiling for model-free OOM testing. The worker checks
available host memory before starting the pressure probe. The runner sends the
authenticated qualification request over the existing private control network
so the waiting client stays outside the worker's memory limit.

The full run covers application/portable tests, formatting/types, migration drift,
actual boundary/restart qualification, all eight trusted candidate checks, browser
PNGs, and quiescent backup/restore with fresh authority. Candidate validation
uses fresh snapshots, trusted image tools, and local disposable PostgreSQL inside
the worker. Dependency changes use run-bound artifacts without replacing trusted
tools or building runtime images.

Use `--candidate <checkout> --commit <sha>` for exact Git object input. The
operator copies only objects/ref metadata into an input image, never host Git
configuration, hooks or credentials. Git reads and source freezing happen in a
container. Local runs without exact input are labeled disposable snapshots and
must not be presented as proof of a committed revision.

The **Four-container checks** workflow verifies the Python locks before starting
the four required checks. A failed preflight also fails **Run test.sh**.
The required checks are
**Run test.sh**, **Validate candidate**, **Qualify OCI executor**, and
**Check native Codex image**. They exercise actual Docker jobs on the exact
candidate revision. The candidate job uses `integration` mode to run packaging,
worker qualification, candidate validation, browser and recovery checks while
the unit job runs the application and portable suites. Local `bash test.sh`
still runs everything. Repository protections and
workflow producer identities are separate trusted configuration and must not be
bypassed. No check starts paid agents or enables processing.

See [Dependency maintenance](dependency-maintenance.md) for proposal review and
security alert triage.

## Drain, backup and upgrade

### Upgrade from Django 4.1 to 5.2 LTS

Use the drain and backup procedure below, and record the exact pre-upgrade image
set. Django 5.2 requires PostgreSQL 14 or newer. The Compose PostgreSQL 17
image and the PostgreSQL 15 server in the validation worker both meet that
requirement.
Restore a verified pre-upgrade backup into a separate project using
its matching checkout and images for rollback.

### Upgrade an installation created before the Viberr rename

Use the previous release and its existing environment to drain the controller,
finish or reconcile its work, stop the state writers and verify a backup using
the procedure below. The app, runner and worker exchange version-bound
requests and must be upgraded together.

For the first Viberr start, carry forward the existing Compose project, data
project, PostgreSQL database and PostgreSQL role. Set these in the new
checkout's private `.env`. The former default installation uses these values.

```dotenv
COMPOSE_PROJECT_NAME=vibearr
VIBERR_DATA_PROJECT=vibearr
VIBERR_POSTGRES_DB=vibearr
VIBERR_POSTGRES_USER=vibearr
```

Use the values configured in your installation if they differ. Rename any
other configured `VIBEARR_` environment keys to `VIBERR_` and keep their
values, including credentials. Keep the previous Compose project override so
Compose continues to select the existing secrets, logs, database and controller
volumes. Run `docker compose volumes` and check that it lists the existing
volume names before starting. Confirm the existing database
and role against the previous deployment configuration.

Startup migrates saved validation settings to the Viberr profile. The new
controller still recognizes GitHub labels and publication markers created by
the earlier release. Qualify the new worker boot while processing is drained.

The forward upgrade path starts with an existing stack using canonical Viberr
service, volume and configuration names and the migration history through
`projects.0001_initial`, `work_queue.0001_initial` and
`runner_control.0002_tokenbudget_runnersettings_token_budget`. Keep databases,
private state and backups from before that schema separate. Use fresh volumes
for a new installation.

Startup applies the pending forward migrations. The old **Autonomous** setting
becomes **Monitored** and **Fix issues**, both carrying its previous value.
On upgrade from the baseline, PR reviews, analysis and their optional GitHub
posting switches start off.

The shared-runner upgrade disables profile processing and keeps saved
schedules, sync interval and existing assignments. It transfers unambiguous
grants and project approvals. Resolve any ambiguous budget selection or project
access in the UI. **Tasks per turn** starts blank. The former cap of one task
per window can become continuous work throughout an open window. Review priority
and set turn sizes before resuming. A lone assigned profile starts first.
Unassigned and disabled profiles stay dormant.

The token-budget upgrade retains each compatible runner policy and preserves
subscription usage and refill history across the restart. Review any runner
held by a conflict between its saved routes and an approved project override
in **Code Runners → Token budgets** before resuming its subscription work.
[Token budget assignments and migration](runner-settings.md#token-budgets).

If legacy profiles are assigned to several identities, review each affected
profile. Reconcile pending work with the original controller before retiring
its identity. When only the intended enrolled Docker identity is enabled, an
operator can explicitly assign an existing disabled profile to it.

```sh
docker compose run --rm app python manage.py provision_runner ENROLLED_NAME --assign-profile PROFILE_ID
```

This keeps the profile disabled and leaves historical evidence and its original
grants intact. Confirm affected project access and the intended preflight grants
for the enrolled identity before enabling the reassigned profile.

Before upgrading, drain while the trusted controller is running. Wait for
confirmed idle state before stopping services and taking a quiesced backup.

```sh
docker compose exec --user 10001:10001 runner python -I -m viberr_runner.drain on &&
docker compose exec --user 10001:10001 runner python -I -m viberr_runner.drain wait --timeout 3600 &&
docker compose stop runner worker app &&
bash deploy/docker/operations.sh backup --quiesced
```

If the wait times out or fails, the chain stops before service shutdown or
backup. Leave the drain requested and services running so the controller can
finish or recover owned work. Check the failure and retry the chain after
resolving it.

The backup job requires the explicit flag, no running app/runner/worker services
and no active database runs. PostgreSQL remains running for its logical dump.
The snapshot binds database fingerprints, the current private-volume recipe,
encrypted connections, keys, journals, receipts and subscription login state with
hashes, ownership and permissions. Treat backups as credentials. Record the
reported backup UUID and volume. Verify the backup by [restoring into a
separate project](#restore-into-a-separate-project) with processing disabled.

Connection journal compaction creates replay receipts in the private runner
volume. Keep the complete runner volume in backups. For a rollback to a runner
image predating connection compaction, use the matching quiescent backup and
recovery procedure. Earlier images do not read these receipts. Reconcile any
operations after the backup before allowing dispatch.

After verifying the separate restore, return to the original installation's
checkout and deployment environment in a separate shell. Build reviewed images
with `bash run.sh --build`. While still drained, disable or pause previously
enabled configurations in **Configuration → Code Runners**, verify recovery,
and qualify the actual worker boot. Clearing the drain can
immediately reopen claims under saved runner settings. A changed runtime invalidates
prior execution evidence. See [qualification and readiness](#qualification-and-readiness).

The live acceptance tasks use the ordinary controller, which stops taking new
claims while drained. For separately authorized acceptance, verify readiness of
the selected provider, account and model on the same qualified boot. Before
clearing the drain, scope runner and queue eligibility to the designated test
projects and jobs. Check the manual backlog, since pausing project monitoring
still allows manual claims. Keep the drain in place if any ordinary work could
be claimed. See [live acceptance](factory-acceptance.md).

Clear the drain only for that restricted acceptance. Keep ordinary processing
disabled throughout the exercise.

```sh
docker compose exec --user 10001:10001 runner python -I -m viberr_runner.drain off
```

After live acceptance passes on the upgraded stack, recheck runner, project and
queue scope before enabling or unpausing the intended ordinary runners. If
acceptance fails, reapply the drain and keep ordinary processing disabled.

Rollback across schema changes requires the matching snapshot and images;
automatic migration rollback is not promised. Do not blanket-prune Docker state
or affect unrelated installations or external Ollama servers.

## Restore into a separate project

Use a separate operator shell and the checkout matching the snapshot. Choose a
fresh Compose project name, data project name, runner identity and unused loopback
port. All target volumes must be empty. Export distinct image names so builds with
the snapshot's code use tags reserved for the restore. Export
`VIBERR_RESTORE_BACKUP_VOLUME` in this shell because `operations.sh` reads it
directly. Use the original backup volume name and the database/user names from
the snapshot in place of the placeholders below.

```sh
export COMPOSE_DISABLE_ENV_FILE=1
export COMPOSE_PROJECT_NAME=viberr-restore-drill VIBERR_DATA_PROJECT=viberr-restore-drill
export VIBERR_RUNNER_NAME=viberr-restore-drill-runner
export VIBERR_BIND=127.0.0.1 PORT=17777
export VIBERR_POSTGRES_DB=SNAPSHOT_DATABASE VIBERR_POSTGRES_USER=SNAPSHOT_DATABASE_USER
export VIBERR_RESTORE_BACKUP_VOLUME=ORIGINAL_BACKUP_VOLUME
export VIBERR_APP_IMAGE="$COMPOSE_PROJECT_NAME-app:restore"
export VIBERR_RUNNER_IMAGE="$COMPOSE_PROJECT_NAME-runner:restore"
export VIBERR_WORKER_BASE_IMAGE="$COMPOSE_PROJECT_NAME-worker-base:restore"
export VIBERR_WORKER_IMAGE="$COMPOSE_PROJECT_NAME-worker:restore"
export VIBERR_BACKUP_IMAGE="$COMPOSE_PROJECT_NAME-backup:restore"
```

Build the matching app image and restore the files, database and fresh authorities
before starting the application, runner or worker. The archive mounts read-only.

```sh
docker compose build app &&
bash deploy/docker/operations.sh restore-files BACKUP_UUID &&
bash deploy/docker/operations.sh restore-database BACKUP_UUID &&
bash deploy/docker/operations.sh restore-bootstrap BACKUP_UUID
```

File restoration validates the complete archive before extracting. Database
restore uses one transaction and verifies table fingerprints, then disables old
identities and processing. Explicit restored bootstrap archives old controller
state, preserves history, and creates fresh runner authority. It also archives the
restored worker's control state and rotates both control and mediation tokens
before the worker can start. Retired tokens and old qualification reports stay in
private restore history.

Review the restore results and confirm the target before any startup. App startup
can resume GitHub discovery using restored settings even when runner processing is
disabled. For a rehearsal, set the restore project's `app-egress` and
`runner-egress` networks to internal in a Compose override and use only isolated
fixtures for external services. Start only when you intend to run the restored
stack in that environment.

```sh
bash run.sh --build
```

The new worker needs a forced-restart witness and boundary and role/browser
qualification. The runner needs account and delivery acceptance before processing
work. Keep source backups and rollback state until the separate restoration is
verified. To rehearse migrations, follow the [upgrade procedure](#drain-backup-and-upgrade)
in the isolated restore project.

## Browser and artifacts

```sh
bash deploy/docker/operations.sh browser
```

The operator browser runs read-only with no credentials or host checkout. Its
PNGs/report stay in `<project>_browser-artifacts`. Exact-candidate CI supplies
source/image binding; unbound local smoke captures are not native merge evidence.
The four Queue captures cover desktop and mobile under both browser color
preferences. The report records the requested `color_preference` and the
observed dark `theme`. With source binding, the four PNGs and `browser.json`
share one `capture-*` directory. Form screenshots from the configuration
checks use the corresponding `operations-*` directory.
Disposable operations checks submit schedule, token budget and runner forms.
The `runner-budgets-*.png` and `activity-budget-targets-*.png` pairs show
runner budget assignments and Activity targets on desktop and mobile. Queue
readiness checks use synthetic issues to exercise keyboard disclosure,
project-scoped bulk confirmation and individual actions. Look for
`queue-readiness-*.png` and `queue-reset-scope-*.png` in the operations captures.
The `subscription-windows-*.png` pair shows Health with synthetic confirmation,
missing coverage, and an incompatible 5-hour reserve.
The `retained-private-*.png` captures show an eligible candidate and an expired
request in desktop and mobile History. The disposable browser checks a rejected
token against the app. It uses controlled responses to test download verification
and keyboard submission. The two-issue rehearsal separately exercises the
authenticated API and publication recovery.
The ordinary browser smoke previews forms without saving them.
Export selected captures with explicit operator Docker copy and retain them with
release evidence. The worker's model-free `qualify-roles` step separately runs the
registered browser profile after boundary qualification and binds its captured
archive to the current worker boot and immutable source/image identities. Missing
or stale worker browser proof blocks visual reviewer roles. Browser artifacts
are separate from private-state backups.
