# Viberr project plan

The eleven MRs for review items 2–11 and worker memory (item 15) have merged.
Hardening items 12–14 remain separate live checks. The proposed TokenTock
roadmap has its own MR numbering. Keep processing disabled until the installation
and its selected accounts and models pass acceptance.

- [Hardening work](#hardening-work) records the merged changes and their acceptance criteria.
- [TokenTock trial roadmap](issue-triage-plan.md#merge-order) covers the MRs
  for issue triage, automatic builds, reviews, delivery and per-runner token budgets.
- [Automatic development environments](automatic-environments-plan.md) breaks
  repository-driven setup, safe reuse and mobile verification into parallel MRs.
- [GeminiCLI pilot](#geminicli-pilot) remains blocked on provider evidence.
- [Release acceptance](#release-acceptance) separates Docker evidence from the
  live checks that still require authorization.
- [Completed work](#completed-work) links to the earlier designs and results.

Operator sign-in (item 1) remains outside this batch. Use a trusted private
network or authenticated proxy for the [operator UI](../README.md#start-with-docker).
Keep ordinary processing disabled. These MRs do not authorize deployment,
provider sign-in, paid model calls or live GitHub delivery tests.

## Hardening work

The table records the branch, PR and merge commit for each item. “Needs”
lists its prerequisites. The original problem statements, delivery process
and acceptance criteria below are preserved for regression checks.

| Item | Change | Branch | Needs | Status |
| --- | --- | --- | --- | --- |
| 3 | [Recover after a worker restart](#worker-restart-recovery) | `fix/03-worker-recovery` | — | Merged [#225](https://github.com/innateessence/viberr/pull/225) ([0dec9a9](https://github.com/innateessence/viberr/commit/0dec9a9c6bec299035ede1d385e6d0d8ea40f010)) |
| 2 | [Retire finished connection records](#connection-retention) | `fix/02-connection-retention` | 3 | Merged [#232](https://github.com/innateessence/viberr/pull/232) ([112cf8e](https://github.com/innateessence/viberr/commit/112cf8e7a56db5bb9575312b561b571e7a5bc2a5)) |
| 15 | [Make worker memory configurable](#worker-memory-limit) | `feat/15-worker-memory` | — | Merged [#224](https://github.com/innateessence/viberr/pull/224) ([84e48f5](https://github.com/innateessence/viberr/commit/84e48f539d5dbe43ce2a155c15154755bff8f8d6)) |
| 4 | [Upgrade Django](#django-upgrade) | `upgrade/04-django-lts` | — | Merged [#226](https://github.com/innateessence/viberr/pull/226) ([7998474](https://github.com/innateessence/viberr/commit/7998474984e6fb5a6db462e5d1ed70bb6106ecc2)) |
| 8 | [Keep the UI available during scheduler failures](#scheduler-resilience) | `fix/08-scheduler-resilience` | 4 | Merged [#228](https://github.com/innateessence/viberr/pull/228) ([101287e](https://github.com/innateessence/viberr/commit/101287e4e8b35803308efce53d8796147115067c)) |
| 11 | [Explain blocked work in Health](#health-and-diagnostics) | `feat/11-health-diagnostics` | 2, 3, 8 | Merged [#234](https://github.com/innateessence/viberr/pull/234) ([5eca031](https://github.com/innateessence/viberr/commit/5eca0313e2440dbf9455c37c0433e3d22a8aa02f)) |
| 9 | [Separate dependency sets](#dependency-cleanup) | `build/09-dependency-sets` | 4 | Merged [#227](https://github.com/innateessence/viberr/pull/227) ([8bdd6ad](https://github.com/innateessence/viberr/commit/8bdd6ad8767a96ba07990996256837f740484050)) |
| 10 | [Automate update proposals and alerts](#dependency-maintenance) | `ci/10-dependency-updates` | 9 | Merged [#230](https://github.com/innateessence/viberr/pull/230) ([bda9732](https://github.com/innateessence/viberr/commit/bda973280d638c9910a4756858538faa7655758d)) |
| 7 | [Bound logging overhead](#logging-performance) | `perf/07-system-logs` | 8 | Merged [#231](https://github.com/innateessence/viberr/pull/231) ([c102593](https://github.com/innateessence/viberr/commit/c102593c3c9212c485d47ae0f133f6c98427c2e3)) |
| 5 | [Simplify queue decisions](#queue-service-refactoring) | `refactor/05-queue-decisions` | 4 | Merged [#229](https://github.com/innateessence/viberr/pull/229) ([11ffc6b](https://github.com/innateessence/viberr/commit/11ffc6b20f72dd8d87816772f1af647579774eca)) |
| 6 | [Separate runner lifecycle phases](#runner-lifecycle-refactoring) | `refactor/06-runner-lifecycle` | 2, 3 | Merged [#233](https://github.com/innateessence/viberr/pull/233) ([c536dbb](https://github.com/innateessence/viberr/commit/c536dbbb7423827770eb28069e17c924c4dfa661)) |

Fix recovery before retiring records so an interrupted task keeps its evidence.
Upgrade Django against the current dependency layout before separating dependencies.
Collect real health signals before building their UI. Save the two refactors
until the behavior they must preserve is covered by regression tests.

### How to deliver each MR

1. The lead checks prerequisites and assigns **one GPT 6.2 Sol subagent**
   (`gpt-6.2-sol`) per item. Give it the item, relevant files, acceptance tests
   and [repository rules](../AGENTS.md). Work in parallel in separate isolated
   checkouts. Branch from current `main` for independent work. For dependent
   work, target the prerequisite branch so the diff covers just one item.
2. The Sol subagent reproduces the bug or records current behavior, adds tests,
   implements the change and updates affected operator docs. Include migrations
   for model changes. Report the commit, changed behavior, test results, skips,
   remaining risks and rollback steps to the lead.
3. The lead reviews the diff against the item's acceptance criteria, checks
   failure paths and verifies the exact commit. Return corrections to the same
   subagent in the same MR. Keep unrelated changes out. A human reviews and merges.
4. Before merging a dependent MR, confirm all prerequisites have merged into
   `main`. Retarget the MR to `main`, reconcile its changes and verify the new
   diff and checks. For example, item 11 targets item 2 and also needs item 8.
   Keep test evidence in the MR and record the merge commit here. Move finished
   work into the [history](#completed-work) when the batch closes.

Follow [Docker validation](docker-operations.md#development-and-ci). Start with
focused tests such as `bash test.sh work_queue.test_concurrency`, then run
`bash test.sh` in the disposable project. Verify all four required CI checks
on the final commit. Include desktop and mobile captures for UI changes.
Preserve the [four services](architecture.md), single active slot, separate
credentials, isolated worker and human-only merges throughout.

For schema, journal or image changes, rehearse an upgrade on populated fixtures
and a rollback with matching images and a verified [backup](docker-operations.md#drain-backup-and-upgrade).
Stop on lost evidence, unexpected writes, changed grants or duplicate execution.
Keep uncertain work blocked and reconcile the original operation before retrying.

### Worker restart recovery

**Item 3.** An unfinished connection from a previous worker boot raises
`Conflict` in [CompactConnections.reconcile](../viberr_runner/compact_connections.py).
The supervisor handles an unavailable executor but exits on this conflict.

- Keep the supervisor and read-only status available. Distinguish an earlier
  boot on the same worker from a replaced instance. Use the original operation
  identity and [termination evidence](../viberr_runner/native_resources.py)
  for recovery. Never make an old grant valid on a new boot.
- Block new claims while termination or credential return is uncertain. Show
  what needs operator action. Document the safe path in [recovery](runner-recovery.md).
- **Pass when** interrupted setup and agent operations survive two reconciliation
  cycles and a controller restart. Test missing or mismatched evidence, a lost
  login return and a verified termination. No prompt, push or PR is duplicated.
  Requalify the new worker boot before dispatch.

### Connection retention

**Item 2.** The runner counts finished records against the 1,000-record limit
in [prepare and activate](../viberr_runner/compact_connections.py). Restarting
does not recover capacity. One task can create several records.

- Connect cleanup to [acknowledged terminal runs](../runner_control/retention.py)
  and [runner maintenance](../viberr_runner/maintenance.py). Keep enough durable
  identity and receipt data to reject replay. Preserve pending, revoked but
  unresolved, unacknowledged and wrong-run records.
- Make cleanup bounded, safe to repeat after interruption and coordinated with
  login ownership. Support installations already at capacity. Report counts,
  the limit and the reason cleanup could not proceed.
- **Pass when** tests cover 999, 1,000 and more than 1,000 cumulative operations.
  Eligible history frees capacity for both setup and agent operations after a
  restart. With no eligible records, admission stays blocked, existing work can
  finish and an unsuccessful admission leaves no stray login lock.

### Worker memory limit

**Item 15.** Raise the worker container's default memory ceiling from 4 GiB
to **8 GiB**. Use a single operator setting, `VIBERR_WORKER_MEMORY_LIMIT`.
Document `8g` in `.env.example`. At a separately approved rollout, set
`VIBERR_WORKER_MEMORY_LIMIT=32g` in this installation's untracked `.env` only.

- Use the same value for the worker's `mem_limit` and `memswap_limit` in
  [Compose](../docker-compose.yml). Keep the other services, CPU, PID and
  workspace limits unchanged. Preserve any stricter per-task policies.
- Use the configured ceiling consistently in registered worker profiles,
  [slot checks](../viberr_executor/slot_safety.py), [deployment audits](../deploy/docker/audit.py)
  and [qualification evidence](../viberr_runner/compact_evidence.py). Reject
  invalid, unlimited or mismatched values. Task input cannot change the ceiling.
- **Pass when** disposable tests verify the unset default and the 32 GiB
  override against rendered Compose settings, Docker inspection and the worker
  cgroup. Test a mismatched limit and stale proof. Keep CI independent of the
  local override and run memory pressure tests only with sufficient host capacity.
- **Rollout and rollback.** Check available memory, drain, recreate the worker
  and requalify the new boot. Verify the effective 32 GiB limit. To return to
  8 GiB, remove the override and repeat the same procedure.

### Django upgrade

**Item 4.** Upgrade Django 4.1.3 to the latest supported 5.2 LTS patch for
Python 3.12. Check the [support table](https://www.djangoproject.com/download/).
Review intervening deprecations, PostgreSQL behavior, middleware, forms and
typing compatibility. Align [application pins](../requirements.txt) and
[validation pins](../viberr_executor/validation-requirements.txt) in this MR.

**Pass when** a fresh database and a populated upgrade both pass migration
drift and Django checks. Verify existing queue claims, credential reads,
sessions, forms, static assets, admin and browser flows. Exercise concurrent
claims and restore a pre-upgrade backup using its matching image set.

### Scheduler resilience

**Item 8.** [The app supervisor](../deploy/docker/application.py) stops both
children if either exits. [The scheduler](../work_queue/management/commands/run_scheduler.py)
also runs imports, PR observations and login cleanup in sequence.

- Supervise the scheduler independently inside the app container. Bound retries
  with backoff, prevent overlapping children and preserve graceful shutdown.
  Keep a failed web server visible to Docker. Distinguish web readiness from
  scheduler progress and report stale work even while a lease renews.
- **Pass when** a failed import, slow GitHub read, stalled cleanup, scheduler
  exit and database outage each have a recovery test. A scheduler-only failure
  leaves the UI usable. Recovery respects existing leases and stale tokens,
  gives each job type a turn and never duplicates a claim or external write.

### Health and diagnostics

**Item 11.** Extend the existing Health and Activity views using bounded,
redacted reports from items 2, 3 and 8. Show connection capacity, last cleanup,
blocked recovery, worker qualification, scheduler progress and the time each
was observed. Give an actionable next step for each hold. Keep the machine
health probe small and distinguish stale data from a healthy idle system.

**Pass when** tests cover healthy, near-capacity, full, recovering, stale,
unknown and cleared states. Verify desktop and mobile layouts, missing reports,
credential redaction and bounded query counts. Loading Health must never start
work or contact a provider. Link each action to the [operator guide](docker-operations.md#troubleshooting).

### Dependency cleanup

**Item 9.** Trace how the [Dockerfile](../Dockerfile), [worker image](../viberr_executor/Worker.Dockerfile),
packaging jobs and [validation profile](../viberr_executor/validation_profile.py)
consume requirements. Separate application runtime, developer tools and trusted
validation dependencies. Define how to regenerate pins and detect drift.
Preserve the exact requirements digest used to bind candidate checks.

**Pass when** a clean build starts all four services, the application runs
without Black, Ruff, mypy or stubs, and the tools and worker retain their
required checks. Test offline installation, unchanged and changed dependencies,
and rejection of candidate attempts to replace trusted tools.

### Dependency maintenance

**Item 10.** Add reviewed update proposals for the supported Python manifests,
Docker bases and pinned GitHub Actions. Use a weekly schedule and group routine
updates to limit noise. Document the owner and review path for security alerts,
provider CLI checksums and pins automation cannot update. Identify any repository
settings an administrator must enable separately.

**Pass when** the configuration validates and representative package, image
and workflow changes reach their intended checks. Show how a maintainer receives
and triages an alert. Preserve immutable pins, limited CI permissions and human
review. Updates must never auto-merge, deploy or start provider sessions.

### Logging performance

**Item 7.** [Log redaction](../system_logs/redaction.py) reads every retained
credential version and [the handler](../system_logs/handlers.py) trims the table
for each event. Measure query counts, decryptions and latency with small and large
credential histories. Use structured, allowlisted fields for routine events.
Keep full redaction for free text and withhold unsafe messages on failure.

**Pass when** repeatable before-and-after measurements show routine events avoid
a full credential scan. Test rotation, revocation, deleted credentials, malformed
payloads and concurrent writes. Preserve the [seven-day and 10,000-entry limits](system-logs.md)
with bounded cleanup, including while the scheduler is unavailable. Storage
failures must not break the caller or expose secrets.

### Queue service refactoring

**Item 5.** Keep mutations, transaction boundaries and public entry points in
[work_queue/services.py](../work_queue/services.py). Extract read-only eligibility,
dependency and priority decisions. Give branch selection a single implementation
for both preview and claim. Avoid schema changes.

**Pass when** table-driven tests show the same order, branch and wait reasons for
manual tasks, issues, follow-ups, reviews and analysis. Exercise competing claims,
stale tokens, retries, deleted items and authorization changes against PostgreSQL.
Keep current API responses and locking behavior.

### Runner lifecycle refactoring

**Item 6.** Keep [NativeLifecycle](../viberr_runner/native_lifecycle.py) responsible
for dispatch and checkpoint ordering. Extract candidate import, validation and
repair into focused phase handlers. Reuse existing delivery and recovery code.
Preserve journal formats, deadlines, model selection and authorization checks.

**Pass when** saved journals from before the change resume at the same phase.
Compare the ordered intents, receipts and terminal results before and after
extraction. Cover private fixes, reviews, analysis, cancellation, repair exhaustion,
interrupted validation and lost publication responses. Each external effect
must occur at most once.

## GeminiCLI pilot

**Blocked.** The first target is one private incoming PR review using a personal
Google AI Plus account within its included weekly allowance. GeminiCLI is
unavailable for saved connections and native execution. This pilot is separate
from the hardening MRs. Existing profiles and grants must stay unchanged.

[MR 221](https://github.com/innateessence/viberr/pull/221) added offline checks
for the pinned Antigravity CLI 1.6.3, weekly quota parsing, reserve gates and
private review fixtures. The [qualification guide](geminicli-login-qualification.md)
records the signed-out results, ARM64 status and account discovery procedure.
Use **GeminiCLI** in the UI, `geminicli` as the provider ID, `login` as the
credential kind and the unmodified `agy` executable inside Docker.

### Evidence required before integration

Verify the [provider terms](https://antigravity.google/terms/), [available allowance](https://antigravity.google/docs/plans/)
and data-use settings before approving any private source. Keep authentication,
refresh and provider requests inside the official CLI. If any check below fails,
record the blocker and keep the route unavailable. Never substitute API keys,
credit overages, a browser profile, direct token calls or pooled personal logins.

1. **Runtime.** Verify Linux x86-64 and ARM64 checksums, flags and offline
   diagnostics in disposable images. Disable updates and remote or shared
   sessions. Prove login, quota and model traffic each use only their scoped
   [network destinations](https://antigravity.google/docs/business/networking/).
   Prove private input stays inert and all tools can be disabled.
2. **Identity.** With separate account authorization, verify a stable identifier
   through a supported CLI interface. Test isolated sign-in, runner restart,
   handoff to an empty worker home, renewal, account switch and logout. Keep
   CLI-managed storage and any keyring or session bus inside Docker.
3. **Allowance.** Verify that `agy models` and [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage/)
   make no inference requests. Confirm the exact model IDs, shared weekly
   bucket, units, total and reset. A successful login or a model name alone
   cannot establish eligibility.

### Integration sequence

1. **Connect one subscription.** Extend [browser login](../credentials/browser_login.py),
   [managed login](../viberr_executor/managed_login.py) and runner mediation.
   Bind the challenge to the browser session, connection version, enrolled
   runner and execution lease. Validate the authorization URL and callback.
   Commit a staged login only after approval of its fingerprint. Protect codes,
   identity and CLI state from logs and browser history. Keep durable state in
   the private runner volume. Pass only selected opaque state to the task.
   Serialize usage and renewal. Accept renewal only after confirmed termination
   and same-account verification. Test duplicate, reconnect, revoke and disconnect
   behavior. Include choice migrations without granting project access.
2. **Enforce weekly quota.** Scope **Test connection** to the operator's request.
   Return only validated model IDs and status, expiring suggestions on any
   session, account or version change. Require [preflight and project grants](runner-credentials.md)
   for scheduled reads. Use bounded CLI output and deadlines. Share one verified
   allowance per subscription across profiles. Require a fresh reading strictly
   above reserve before claim, probe and prompt, even with the default zero
   reserve. Reject stale, missing, ambiguous or exhausted readings. Recheck
   after reset. For this pilot require zero five-hour reserve and zero weekly
   drain. Preserve Codex and Claude policies. Back off on quota errors without
   switching accounts, models or billing inside a claim.
3. **Restrict routing.** Enable only the incoming review route on a disabled test
   profile. Pin the verified model, credential version and worker identity in
   [task routes](../runner_control/task_routes.py) and [dispatch](../viberr_runner/shared_dispatch.py).
   Reject factory review and decision roles on both sides until qualified.
   Approve one Private test project with GitHub read access and posting off.
   Show remaining quota, observation time and provider-reported reset in Activity.
4. **Run one private review.** Use the [private review contract](runner-execution-policy.md)
   and [headless CLI](https://antigravity.google/docs/cli/headless/) from an empty
   directory. Send one canonical JSON event over stdin and close it. Use
   `stream-json` input and output, explicit model and bounded print timeout.
   Set `useG1Credits: false`. Disable slash expansion, hooks, plugins, MCP,
   subagents and shell, file and web tools. Reject alternate endpoints and
   repository overrides. Require an empty tool registry, one conversation,
   matching model, one successful terminal event, zero exit and protected worker
   receipts. Reject tool use, permission denials, conflicting or truncated output.
   Validate the greeting probe and full review result independently.
5. **Qualify the pilot.** Run the disposable checks, provider regression tests
   and desktop/mobile captures. With separate live authorization, verify the
   account and model on the qualified boot. Use small and near-limit synthetic
   PRs with known findings at both ends. Confirm complete input, the correct
   model and private findings in History, unchanged source, zero GitHub writes
   and a subsequent quota reading. Exercise interruption and renewal without
   replaying a prompt. Only then consider private analysis, private fixes and
   separately qualified [factory roles](native-factory-conformance.md), in order.

For rollback, disable the pilot, drain and reconcile work, withdraw grants and
disconnect the login. Preserve history and other accounts. Restore matching
images and a verified pre-upgrade backup if schema rollback is necessary.

## Release acceptance

**Live acceptance remains pending.** The following checks apply independently
of the hardening MRs. A working login or a passing CI run cannot qualify live work.

### Engineering evidence

Use this checklist for each release candidate. Record results against its
commit and boot so later releases cannot inherit an earlier pass.

Bind the exact source revision, four immutable service images, observed container
identities and authenticated boundary and role reports to the current worker
boot. The [full Docker harness](docker-operations.md#development-and-ci) must
observe the same four container IDs through startup, boundary, dependency,
candidate, browser and pre-backup phases. Verify the original response envelopes,
canonical hashes and source/image identities for all eight proofs.

- [ ] Resource limits and responsive control under load.
- [ ] Worker restart and reconciliation of the original operation.
- [ ] Runner restart and durable controller recovery.
- [ ] Execution after a dependency change.
- [ ] Trusted candidate validation using the image-owned checks.
- [ ] Browser PNGs bound to the tested source.
- [ ] Offline installation of runner and executor distributions.
- [ ] Quiescent backup and restore with fresh authority.

Keep evidence with each tested revision. A summary cannot replace missing
proof. Rehearse fixes, reviews and analysis across ten controlled projects,
including Projects, pause, restart and authorization changes. Check that no
duplicate or unauthorized post appears.

### Live checks under separate authorization

Follow [worker readiness](docker-operations.md#qualification-and-readiness)
and limit eligibility to designated projects and jobs. Keep ordinary processing
off. Use the [read-only acceptance observer](factory-acceptance.md) to collect
resumable evidence. It cannot start work, publish or merge.

- **12 · Provider acceptance.** Verify the actual selected provider, account,
  model, authentication and renewal on the current boot. Exercise real sessions,
  quota exhaustion and missing capabilities. Treat unsupported readings as unknown.
- **13 · Workflow acceptance.** Complete two genuine dependent source tasks with
  trusted checks and reviews. A human merges A. Start B only after verifying that
  merge and its ancestry, then have a human merge B. Test independent work during
  review, failed checks, requested repairs, fork delivery, private and authorized
  published PR reviews, and a scheduled analysis that files a verified issue.
- **14 · Interruption testing.** Exercise cancellation, controller and worker
  restarts and lost responses during real work. Reconcile the original run,
  verify charges and confirm no duplicate prompt, push or GitHub post.

If proof is incomplete, keep the affected route disabled. Deployment requires
its own approval. See [operations](docker-operations.md), the [factory execution
contract](factory-execution.md) and [recovery](runner-recovery.md).

## Completed work

Viberr supports issue fixes, incoming PR reviews and scheduled Python analysis
through one shared runner slot. The [product overview](product-overview.md)
and [architecture](architecture.md) describe current behavior.

| Delivered | Historical evidence |
| --- | --- |
| Runner recovery, connection retention, worker memory, Django, scheduling, diagnostics, dependencies, logging and refactoring, 11 MRs | [Changes and merge commits](#hardening-work) · [Remaining live checks](#live-checks-under-separate-authorization) |
| Project monitoring, queue and three workflows, 16 MRs | [Integrated revision](https://github.com/innateessence/viberr/commit/aa86eaebc407a43b067b65641e6255f706529e13) · [Original scope](https://github.com/innateessence/viberr/blob/c7fbe8b328f669c709e7fb53d10cc64ce7e348fb/docs/project-monitoring-plan.md) · [Test results and captures](https://github.com/innateessence/viberr/blob/c7fbe8b328f669c709e7fb53d10cc64ce7e348fb/docs/implementation-progress.md) |
| Shared runner, account budgets, routing and diagnostics, 14 MRs | [Final merged MR](https://github.com/innateessence/viberr/pull/220) · [Design and scenarios](https://github.com/innateessence/viberr/blob/c7fbe8b328f669c709e7fb53d10cc64ce7e348fb/docs/shared-runner-plan.md) · [Rollout record](https://github.com/innateessence/viberr/blob/c7fbe8b328f669c709e7fb53d10cc64ce7e348fb/docs/shared-runner-progress.md) |
| Viberr rename and saved-profile migration | [MR 222](https://github.com/innateessence/viberr/pull/222) · [Upgrade instructions](docker-operations.md#upgrade-an-installation-created-before-the-viberr-rename) |
