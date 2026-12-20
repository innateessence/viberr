# Vibearr

A self-hosted \*arr app that fixes GitHub issues, reviews incoming pull requests,
and scans Python projects with Codex, Claude Code or OpenCode. Vibearr schedules
isolated work and records checks and findings. Humans decide whether to merge
each pull request and perform every merge. See the [product overview](docs/product-overview.md).

The stack has **four persistent containers**: `app`, `postgres`, `runner`, and
`worker`. Test databases, candidate applications and browsers run temporarily
inside the execution worker. No Docker daemon or host checkout is available to
runtime code. See the [architecture](docs/architecture.md).

![Vibearr Projects overview with workflow and state filters, outstanding PRs, findings, and recent activity across ten sample projects](docs/screenshots/overview/overview-all-desktop.png)

## Start with Docker

Docker Engine and Compose are the runtime prerequisites. All application, Git,
coding, migration, test, packaging, browser and recovery processes run in Docker.

Existing canonical Vibearr stacks support forward upgrades. Drain and take a
quiesced backup before upgrading, then requalify before resuming processing.
Keep state from before the canonical schema separate. See [drain, backup and upgrade](docs/docker-operations.md#drain-backup-and-upgrade).

For a fresh installation, start the stack on fresh volumes and create an admin user.

```sh
cp .env.example .env
bash run.sh --build
docker compose run --rm app python manage.py createsuperuser
```

Open [localhost:7777](http://127.0.0.1:7777/). Fresh initialization generates
credentials in private named volumes. The runner starts with processing disabled.
The app supervises its web server and the durable scheduler for GitHub discovery.

See [Docker operations](docs/docker-operations.md) for subscription login, external
Ollama, qualification, backup and restoration. Codex and Claude Code use selected
subscription logins; OpenCode uses an operator-provided Ollama server and installed
model. Starting Vibearr never calls a paid model, starts Ollama, or downloads a model.

## Configure work

1. In **Projects**, add an HTTPS GitHub repository and choose its base branch.
   New projects start with monitoring, all three workflows and optional GitHub
   posting turned off. They default to **No supported checks**.
2. In **Settings**, select a GitHub import credential. In **Coding Runners**,
   select the provider, account, model, GitHub read credential and schedule.
   Use a separate publication credential for any authorized GitHub writes.
   See [runner settings](docs/runner-settings.md) and [credential grants](docs/runner-credentials.md).
3. Turn on **Monitored** and the workflows you want. **Fix issues** needs supported
   checks and publication access to deliver a PR. **Review PRs** can run privately
   with read access. **Analyze project** needs **Python 3.12 unittest** checks.
   Use **Pause** or **Resume** to control monitoring while keeping those choices.
4. Keep runner processing disabled until the actual worker boot and selected
   provider, account and model pass acceptance. See the [release requirements](docs/vibearr-mvp.md).

Use the **Projects** filters to find waiting work, projects that need attention,
and projects with outstanding Vibearr PRs or active findings. Each row shows
its latest recorded activity and its last successful GitHub sync. Follow the
pending count to queued tasks, or choose **View queue** for all work on that
project. **Queue** at `/queue/` also accepts manual tasks, as does the CLI.
Existing filtered Queue bookmarks redirect there with their filters intact.

This is a single-user application for a private network. The browser UI has no
login requirement. Admin access and bearer-authenticated APIs have separate
credentials. Keep it on a private network or behind an authenticated proxy.

## Submit work from the terminal

The standalone HTTP client is `vibearr`; it has no Django or database dependency.
Run it through the app image entrypoint to load the private queue credential:

```sh
docker compose run --rm -e VIBEARR_URL=http://app:8000 app python -m vibearr projects
docker compose run --rm -e VIBEARR_URL=http://app:8000 app python -m vibearr add \
  --project 12 "Add CSV export" --instructions "Include active filters." --priority normal
```

Use a project ID from `projects`. Successful submissions print the work item ID;
errors exit nonzero. Explicit client configuration uses `VIBEARR_URL` and
`VIBEARR_API_TOKEN`.

## Factory workflow

```text
Issue → Intake → Specification → Build → Trusted checks → Reviews → Decision → PR → Human merge
```

Only the builder may change candidate source. Code review always runs; trusted
changed paths route security and UI/UX reviews. Repairs share a frozen bounded
budget, including an explicit zero-repair setting. New candidates require fresh
checks and reviews. See [factory execution](docs/software-factory-plan.md) and
[review routing](docs/factory-routing.md).

Engineering qualification covers the isolated runtime. The live release gates
include the selected account and model, failure scenarios, and two verified human
merges. See the [release contract](docs/vibearr-mvp.md) and [acceptance observer](docs/factory-acceptance.md).

## Develop and operate

```sh
bash test.sh
bash test.sh work_queue.test_api
docker compose run --rm app python manage.py makemigrations --check --dry-run
docker compose run --rm app python manage.py check
```

The Docker check harness uses disposable projects for tests, formatting/types,
source-bound validation, distribution builds, worker qualification, browser
captures and backup/restore. It never substitutes host execution or model calls.

| Directory | Responsibility |
| --- | --- |
| `work_queue/` | Queue, import scheduling, shared submission services, UI and API |
| `projects/` | Repository configuration |
| `credentials/` | Encrypted credentials and settings |
| `runner_control/` | Runner APIs, frozen context/plans, artifacts and operator views |
| `system_logs/` | Redacted application event history |
| `vibearr_runner/` | Independent supervisor, native adapters, recovery and Git delivery |
| `vibearr_executor/` | Trusted worker, authenticated client and task isolation |
| `vibearr/` | Standalone HTTP CLI |
| `vibearr_app/` | Django configuration |
| `deploy/docker/` | Image-owned checks and explicit Docker operations |

PostgreSQL data and runner journals live in named volumes. `docker compose down`
preserves them; `--volumes` removes them. Backups include private credentials and
must be treated accordingly. See [operations](docs/docker-operations.md),
[recovery](docs/runner-recovery.md), [runner settings](docs/runner-settings.md),
[credential boundaries](docs/runner-credentials.md), and [control API](docs/runner-run-api.md).
