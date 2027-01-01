# <img src="docs/images/shared-runner/viberr-v.svg" alt="" width="44" height="44" align="center"> Viberr

Viberr is a self-hosted app that discovers GitHub work and uses Codex, Claude
Code or OpenCode with your Ollama server to run three workflows.

- **Fix issues** and save a tested change privately or open a pull request.
- **Review PRs** and save findings privately or post eligible review comments.
- **Analyze project** on a schedule and optionally file issues for verified failures
  in supported Python calculations.

You choose which repositories to monitor, which accounts may receive source
and which GitHub writes to allow. **Humans decide whether to merge and perform
every merge.** See the [product overview](docs/product-overview.md).

![Viberr Dashboard with queued work, contribution counts, account reserves and projects, captured with sample data](docs/screenshots/shared-13/mixed-dashboard-desktop.png)

## Start with Docker

**Use a trusted private network or an authenticated proxy.** The routine browser
UI, including Connections and Settings, is accessible without signing in.
The default address binds to loopback.

With Docker Engine and Docker Compose installed, run these commands from a fresh
checkout with fresh volumes. For an existing installation, follow the
[upgrade instructions](docs/docker-operations.md#drain-backup-and-upgrade) first.

```sh
cp .env.example .env
bash run.sh --build
```

The script builds the images, records the runner and worker image IDs and starts
`app`, `postgres`, `runner` and `worker`. App startup generates missing
credentials in private named volumes, applies migrations and enrolls the Docker
runner. Open the [Dashboard](http://127.0.0.1:7777/). Processing starts disabled.
See [installation details](docs/docker-operations.md#fresh-installation).

## Confirm GitHub discovery

1. In **Connections → Add connection**, save a GitHub fine-grained personal
   access token for the selected repository. Use **Issues: read** for issue
   discovery and **Pull requests: read** for PR discovery.
   [GitHub permissions and connection checks](docs/connections.md#github).
2. In **Settings**, select it as the **GitHub API credential** and save.
   New installations sync every 15 minutes, and the first eligible sync can
   run immediately.
3. In **Projects → Add project**, enter the HTTPS repository URL. Leave the
   base branch blank to use the repository default. Keep **Observe** selected.
   Turn on **Monitored** and **Fix issues** and optionally **Review PRs**.
   Under **Advanced settings**, leave **Checks** on **No supported checks**.
   Save the project and leave all profiles disabled in **Code Runners**.
4. In **Queue**, choose **Sync GitHub now**, then refresh **Queue** until the
   status shows **Succeeded**. Check **Last sync** on the project row and look in
   **Queue** for imported issues or PRs. Older issues can appear with a waiting
   reason while **Backfill issues** is off. The project stays in discovery mode,
   with zero model calls and zero GitHub writes.
   [Discovery and sync rules](docs/github-work-selection.md#synchronization).

## Configure work

- **Observe** discovers work for enabled workflows.
- **Private** lets approved Code Runners work on the project. **History** keeps
  the results and **Findings** shows current review and analysis findings.
- **Contribute** adds separate switches to open and maintain Viberr PRs, post
  PR reviews and file verified issues. Each switch defaults off and each action
  requires publication approval for that project. You can select one saved
  GitHub connection for discovery, source reads and publication.

To prepare for processing, add a provider in **Connections** and grant its
required access under **Manage → Runner preflight**. Configure a profile's
GitHub read credential and **Task models** in **Code Runners**, then confirm
the allowed runners in **Projects**. One profile can use different
accounts and models for fixes, reviews and analysis. Use **Schedules** to
choose processing hours and **Token Budgets** to create subscription reserves
and drain stages for weekly and five-hour windows. Assign these in **Code Runners**.
For fixes, select **Automatic** under **Projects → Advanced settings → Checks**.
Intake uses the pinned repository and issue to choose tools and meaningful
checks. The worker verifies downloads from approved public sources and rebuilds
the setup offline for each exact candidate. **Analyze project** has its own
check selection requirement. [Environment preparation](docs/environment-preparation.md),
[private project analysis](docs/runner-settings.md#private-project-analysis).

Eligible GitHub issues need a private assessment before fix intake. Open
**Readiness details** in **Queue** for holds, prerequisites and private
questions. Open the attempt in **History** for observed setup and check
outcomes and the next action. Use **Retry after changes** when offered or
reset stale issues for another assessment.
[Code runner setup](docs/runner-settings.md#models-and-schedules),
[issue assessment](docs/runner-settings.md#issue-assessment),
[Queue readiness](docs/docker-operations.md#queue-readiness).

**Keep processing disabled until the current worker boot and the selected
provider, account and model pass acceptance.** Check **Activity** and **Health**
for runner holds, **Queue** for discovery errors and **History** for attempt
outcomes. [Troubleshooting](docs/docker-operations.md#troubleshooting),
[worker qualification](docs/docker-operations.md#qualification-and-readiness),
[release acceptance](docs/plan.md#release-acceptance).

## Rehearse a two-issue trial

Run the bootstrap rehearsal against a disposable four-container stack with a
controlled GitHub API and synthetic provider responses.

```sh
bash deploy/docker/checks.sh trial-rehearsal
```

The fixture starts with only `PLAN.md`. It exercises issue discovery, scoped
triage, Automatic checks, review and recovery from lost responses. A simulated
human merge releases the second issue. The report and desktop and phone
captures record the disposable Queue and History workflow. Live discovery of
an unfamiliar setup remains unverified pending a separately authorized blind
trial. Required mobile, device and other visual evidence needs separate
qualification.
Formal release acceptance uses an eligible pair with trusted CI already on
the base and an explicit dependency directive. Applying the scope to a real
project requires separate authorization.
[Rehearsal and operator procedure](docs/docker-operations.md#two-issue-trial),
[formal release acceptance](docs/factory-acceptance.md#freeze-two-actual-source-tasks).

## Operate and develop

- The [project plan](docs/plan.md) tracks the hardening MRs, GeminiCLI
  readiness and the remaining release checks.
- [Docker operations](docs/docker-operations.md) covers provider sign-in,
  builds, maintenance drain, backups, upgrades and restoration.
- [Runner recovery](docs/runner-recovery.md) explains how to reconcile interrupted
  work or an uncertain GitHub write.
- [Architecture](docs/architecture.md) describes the Docker and credential
  boundaries. [Runner API](docs/runner-run-api.md) documents machine control.
- Run `bash test.sh` for the disposable Docker checks, or pass a Django test
  label such as `bash test.sh work_queue.test_api`.
