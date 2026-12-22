# Docker operations

Vibearr ships four long-running containers: `app`, `postgres`, `runner`, and `worker`.
Codex and Claude Code use subscriptions; OpenCode uses external Ollama that the
operator provides. The stack never starts Ollama or downloads models.

All Python, Git, agent, test, browser and recovery processes run in Docker. Host
activity is explicit Docker/Compose orchestration and source/configuration edits.
No host checkout/home/credential mounts, Docker socket, privileged containers,
host namespaces, or automatic production deployment are supported.

## Fresh installation

```sh
cp .env.example .env
bash run.sh --build
docker compose run --rm app python manage.py createsuperuser
```

`run.sh` builds the application, trusted runner, worker toolchain and pinned browser
layer, inspects both actual runtime image IDs, and starts the complete stack.
Override image names through deployment configuration. Direct Compose startup
requires `VIBEARR_RUNNER_IMAGE_ID` and `VIBEARR_WORKER_IMAGE_ID` to match their
installed images; no runtime component can inspect or control Docker.

App startup initializes private named credential volumes without replacing saved
values, waits for PostgreSQL, migrates, and provisions the configured dedicated
runner identity. It then supervises the web server and PostgreSQL import
scheduler. The runner starts idle. Processing is disabled by default. Configuration alone never enables a live provider session.

Vibearr uses a dark palette on desktop and mobile. The sidebar links to every
workspace, configuration and system page. Use **Menu** on small screens.
Connections and Code Runners are still available at `/credentials/` and
`/coding-runners/`. Bookmarks with an old appearance preference still open
the same page.
See the [desktop sidebar](screenshots/shared-01/projects-desktop.png) and
[mobile navigation](screenshots/shared-01/navigation-mobile.png) with sample data.

The UI opens to **Dashboard** at `http://127.0.0.1:7777`. It summarizes stored
runner state, account readings and confirmed GitHub publications. The 24-hour,
7-day and 30-day periods use the first saved confirmation for each upstream
GitHub object. This is when Vibearr recorded the confirmation. GitHub may have
accepted the write earlier. If the evidence needed to date a known PR opening is unavailable, the
Dashboard flags the gap. Private results are available in History.
See the [desktop Dashboard](screenshots/shared-02/dashboard-desktop.png) and
[phone Dashboard](screenshots/shared-02/dashboard-mobile.png) with sample data.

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
runner is enabled, and **Health** for other runner waits. Select a separate GitHub issue-import credential
and configure runner repository and issue credentials and schedules. Manual
issue sync queues a durable job and shows its latest result in **Queue** at
`/queue/`. New settings use a 15-minute GitHub sync interval. Upgrades keep
the saved interval, including 60 seconds. The scheduler wakes every five seconds
between cycles and queues automatic imports when the interval is due and a
monitored project is ready. It uses leases, idempotent imports and retry delays
independently of coding execution.

Open an attempt from Queue, Activity, Findings or History to review its saved
evidence. The return link keeps the source view's filters and page. Queue return links
omit unusually long searches and restart at page 1. From
Dashboard, open the contribution title to see its attempt and retained
publication evidence. Projects, Queue and History reflow into labeled rows
on narrow screens. See the synthetic [workspace previews](screenshots/shared-03/).

In **Projects**, choose **Private**, confirm an approved Code Runner and enable
**Fix issues** with supported checks. In **Contribute**, leave **Open and
maintain Vibearr PRs** off for private fixes. In **History**, open a **Fixed
privately** attempt to see the saved candidate and trusted check results.
Text diffs appear redacted in the attempt and follow context and plan
retention. The attempt reports when a diff is expired, withheld, oversized,
binary or unavailable. Use the code area's scrollbars to inspect long lines.
See the synthetic [desktop History](screenshots/shared-09/history-desktop.png)
and [private fix on a phone](screenshots/shared-09/private-fix-phone.png).

## Subscription login

In **Connections**, save a Codex or Claude Code subscription reference, open
**Manage**, and choose **Connect**. The authenticated runner serves the short-lived
authorization request while execution remains disabled. Complete the provider
authorization from the same Vibearr browser session. See the
[Connections guide](connections.md#codex-and-claude-code).

For CLI recovery, expand **Subscription recovery in Docker** to find the
command for the connection's credential ID:

```sh
docker compose exec runner python -I -m vibearr_executor.managed_login login codex --credential-id 12
docker compose exec runner python -I -m vibearr_executor.managed_login login claude --credential-id 13
```

Open the displayed provider link. Complete Codex's device code in ChatGPT, or
enter Claude's full one-time authorization code at the Docker terminal prompt.
Claude recovery needs an interactive terminal. After CLI recovery from a Vibearr
disconnect, use **Verify Docker login** in **Manage**. A fresh login for the
same subscription is required. No model API key is required.
If the login volume was lost and Docker recovery selected a different
account, create a new connection. Signing out locally preserves the account
association.

On upgrade or restore, use the stored-login check in **Manage** to verify a
legacy login that Vibearr has yet to associate with a subscription. The runner
reads its existing login files without a provider request. Keep the connection
already associated with the subscription when sign-in reports a duplicate.
If several restored connections may share a subscription, use **Test connection**
or **Verify Docker login** on a connection with a stored login first. Once
Vibearr confirms the duplicates, revoke the extra connections and verify the one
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
block further prompts. Select each optional policy under **Connections → Manage →
Subscription budget**. The trusted runner reads Codex and Claude subscription usage
before budgeted work. Both weekly and 5-hour readings must be available and fresh.
Weekly draining uses each subscription’s provider-reported reset time. An Ollama-only
task uses no subscription budget. Existing budgets retain their reserves after
upgrading. If a connection has conflicting old assignments, save an explicit
selection on that connection. Set reserve and drain values in [Token Budgets](runner-settings.md#token-budgets).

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
the worker container, then qualify its new boot without making model calls:

```sh
export VIBEARR_RUNNER_IMAGE_ID=$(docker inspect "$(docker compose ps -q runner)" --format '{{.Image}}')
export VIBEARR_WORKER_IMAGE_ID=$(docker inspect "$(docker compose ps -q worker)" --format '{{.Image}}')
qualification_project=$(docker inspect "$(docker compose ps -q runner)" --format '{{index .Config.Labels "com.docker.compose.project"}}')
runner_probe_ip=$(docker inspect "$(docker compose ps -q runner)" --format "{{(index .NetworkSettings.Networks \"${qualification_project}_worker-control\").IPAddress}}")
app_probe_ip=$(docker inspect "$(docker compose ps -q app)" --format "{{(index .NetworkSettings.Networks \"${qualification_project}_runner-api\").IPAddress}}")
postgres_probe_ip=$(docker inspect "$(docker compose ps -q postgres)" --format "{{(index .NetworkSettings.Networks \"${qualification_project}_database\").IPAddress}}")
qualification_targets="{\"runner\":\"$runner_probe_ip\",\"app\":\"$app_probe_ip\",\"postgres\":\"$postgres_probe_ip\"}"
docker compose exec -T worker python -I -m vibearr_executor.compact_worker restart-witness
docker compose kill -s SIGKILL worker
docker compose up -d --wait worker runner
docker compose exec -T -e "VIBEARR_QUALIFICATION_TARGETS=$qualification_targets" worker python -I -m vibearr_executor.compact_worker qualify
docker compose exec -T worker python -I -m vibearr_executor.compact_worker qualify-roles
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
`/tmp/vibearr-check-*-reports` directory; `VIBEARR_CHECK_OUTPUT` overrides it.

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

The **Four-container checks** workflow runs the four required checks:
**Run test.sh**, **Validate candidate**, **Qualify OCI executor**, and
**Check native Codex image**. They exercise actual Docker jobs on the exact
candidate revision; none is a status-only alias. Repository protections and
workflow producer identities are separate trusted configuration and must not be
bypassed. No check starts paid agents or enables processing.

## Drain, backup and upgrade

The forward upgrade path starts with an existing stack using canonical Vibearr
service, volume and configuration names and the migration history through
`projects.0001_initial`, `work_queue.0001_initial` and
`runner_control.0002_tokenbudget_runnersettings_token_budget`. Keep databases,
private state and backups from before that schema separate. Use fresh volumes
for a new installation.

Startup applies the pending forward migrations. The old **Autonomous** setting
becomes **Monitored** and **Fix issues**, both carrying its previous value.
On upgrade from the baseline, PR reviews, analysis and their optional GitHub
posting switches start off.

The shared-runner upgrade disables profile processing. It retains saved
schedules, existing assignments, grants and approvals. **Tasks per turn**
starts blank, which allows unlimited work while a profile is eligible. Review
priority and choose turn sizes before resuming. A lone previously assigned
profile starts first in the list. Unassigned and disabled profiles stay dormant.

If legacy profiles are assigned to several identities, review each affected
profile. Reconcile pending work with the original controller before retiring
its identity. When only the intended enrolled Docker identity is enabled, an
operator can explicitly assign an existing disabled profile to it.

```sh
docker compose run --rm app python manage.py provision_runner <enrolled-name> --assign-profile <profile-id>
```

This keeps the profile disabled and leaves historical evidence and its original
grants intact. Confirm affected project access and the intended preflight grants
for the enrolled identity before enabling the reassigned profile.

Before upgrading, drain while the trusted controller is running. Wait for
confirmed idle state before stopping services and taking a quiesced backup.

```sh
docker compose exec --user 10001:10001 runner python -I -m vibearr_runner.drain on &&
docker compose exec --user 10001:10001 runner python -I -m vibearr_runner.drain wait --timeout 3600 &&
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
hashes, ownership and permissions. Treat backups as credentials. A backup never
restarts processing.

Build reviewed images with `bash run.sh --build`. While still drained, disable
or pause previously enabled configurations in **Configuration → Code Runners**,
verify recovery, and qualify the actual worker boot. Clearing the drain can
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
docker compose exec --user 10001:10001 runner python -I -m vibearr_runner.drain off
```

After live acceptance passes on the upgraded stack, recheck runner, project and
queue scope before enabling or unpausing the intended ordinary runners. If
acceptance fails, reapply the drain and keep ordinary processing disabled.

Rollback across schema changes requires the matching snapshot and images;
automatic migration rollback is not promised. Do not blanket-prune Docker state
or affect unrelated installations or external Ollama servers.

## Restore into a separate project

Use a new `COMPOSE_PROJECT_NAME` and the same new `VIBEARR_DATA_PROJECT`, retaining
the database/user names from the snapshot. Set `VIBEARR_RESTORE_BACKUP_VOLUME` to
the original source backup volume and `VIBEARR_RUNNER_NAME` to a new identity name.
All target volumes must be empty; source backups are mounted read-only.

With those values exported in the operator shell or deployment configuration:

```sh
bash deploy/docker/operations.sh restore-files BACKUP_UUID
bash deploy/docker/operations.sh restore-database BACKUP_UUID
bash deploy/docker/operations.sh restore-bootstrap BACKUP_UUID
bash run.sh --build
```

File restoration validates the complete archive before extracting. Database
restore uses one transaction and verifies table fingerprints, then disables old
identities and processing. Explicit restored bootstrap archives old controller
state, preserves history, and creates fresh runner authority. It also archives the
restored worker's control state and rotates both control and mediation tokens
before the worker can start. Retired tokens and old qualification reports stay in
private restore history. The new worker needs a forced-restart witness, boundary
and role/browser qualification; the runner needs account/delivery acceptance
before it can process work. Keep
source backups and rollback state until this separate restoration is verified.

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
Only disposable CI runs submit the schedule, token budget, subscription budget
selection and runner forms.
The ordinary browser smoke previews forms without saving them.
Export selected captures with explicit operator Docker copy and retain them with
release evidence. The worker's model-free `qualify-roles` step separately runs the
registered browser profile after boundary qualification and binds its captured
archive to the current worker boot and immutable source/image identities. Missing
or stale worker browser proof blocks visual reviewer roles. Browser artifacts
are separate from private-state backups.
