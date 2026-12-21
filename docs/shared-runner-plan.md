# Vibearr · One runner, multiple accounts

**Proposed roadmap for the next release.** This is a design and implementation
brief for Sol. All work below is pending. The [product overview](product-overview.md)
and [release status](plan-status.md) describe today's application. The
[first 16 MRs](project-monitoring-plan.md) remain a separate, completed engineering roadmap.

The goal is to add a GitHub project, see exactly what Vibearr can do with it,
and leave it working within the accounts, hours and permissions you chose.
On monitored projects, humans alone decide and perform merges. Vibearr never
approves a PR, merges it or enables auto-merge.

| When | What becomes possible |
| --- | --- |
| 01–04 | [Check the new Dashboard](#dashboard-is-the-new-home), manage projects in compact rows and skip idle discovery. |
| 05–07 | [Connect accounts](#connecting-provider-accounts) from the UI and share one budget across profiles using the same account. |
| 08–12 | [Try a private project](#project-controls-and-trust), choose runner priority and optional turns, and have one provider review another's fix. |
| 13–14 | Explain decisions, [rewrite the README and check every guide](#readme-and-documentation) and [prove a safe upgrade](#migration-and-recovery) on disposable fixtures. |

[MR sequence](#build-order-for-sol) · [Acceptance scenarios](#minimum-acceptance-scenarios) · [Review and release](#review-and-release)

## The morning check

Open **Dashboard**. See what ran overnight, what reached GitHub,
what needs attention and how much capacity remains. Follow a result back
to the exact project, run, checks and GitHub object. A quiet night should be
just as easy to explain as a busy one.

Open **Projects** to change what can happen. Start a new repository in
**Observe** with monitoring off. Choose workflows, review the accounts that
could see source, then turn on monitoring. Try **Private** to inspect real
results before authorizing any **Contribute** actions.

Open **Connections** to add a subscription in the browser. Open **Code Runners**
to choose which account and model performs each job. Routine setup requires
no shell, JSON, new container or additional machine identity.

## Interface direction

These design references use fictional data. Runtime screenshots and model
acceptance evidence will come from the later implementation.

**No Vibearr sign-in.** Open directly to Dashboard. All app pages, settings,
connection management and private results are available without a Vibearr
account or password. Treat everyone who can reach the UI as
an operator. Keep the installation on a trusted private network. Anyone with
access can see repository names, PR titles, account balances and retained
work, and can change settings that authorize future work.

![Dashboard concept with current work, confirmed contributions, account reserves and projects](images/shared-runner/dashboard.png)

[Mobile dashboard](images/shared-runner/dashboard-mobile.png) ·
[Projects](images/shared-runner/projects.png) ·
[Code Runner editor](images/shared-runner/runners.png) ·
[Original V concept](images/shared-runner/vibearr-v.svg)

### Navigation and visual language

Use **Vibearr** consistently. Keep the familiar \*arr layout with a slim
left sidebar, compact rows, clear headings and one obvious primary action.
Every configuration page has its own permanent desktop link. Group labels
organize links without hiding them. On phones the same links live in one
keyboard-accessible menu. The current page is always identified.

| Sidebar group | Destinations in order |
| --- | --- |
| Workspace | Dashboard, Projects, Queue, Activity, Findings, History |
| Configuration | Connections, Code Runners, Schedules, Token Budgets, Settings |
| System | Health, Logs |

- Start with an original, bold, open **V**. Use the purple `#AA5CC3` to blue
  `#00A4DC` gradient from [Jellyfin's icon palette](https://github.com/jellyfin/jellyfin-ux/blob/master/logos/SVG/jellyfin-icon--color-on-dark.svg).
  [Jellyfin's branding guidance](https://jellyfin.org/docs/general/contributing/branding/)
  permits the gradient on a distinct design. Keep the silhouette legible at
  16 px. Use the same mark in navigation, browser tabs and touch icons.
- Use a **dark-only** interface with graphite and slate surfaces, high-contrast
  text and blue links and primary actions. Keep the gradient on the mark.
  Green, amber and red indicate status alongside words or symbols. Remove
  the Appearance switch, light palette and theme preference code. Ignore
  old saved preferences and `?theme=light` without breaking bookmarked links.
- Use the current Django templates, shared icons and CSS variables. Reuse
  consistent fields, tables, focus states, notices and empty states. Keep
  destructive actions out of routine rows. Preserve confirmation and recovery
  steps. Keep advanced controls available on demand.
- Desktop should be useful at 1024 px and above. At narrow widths, prioritize
  the name, permissions, current state and next action. Reflow rows into
  labeled sections. Verify keyboard order, visible focus, text contrast,
  long names, 200% zoom and touch targets. Avoid page-wide horizontal scrolling.

### Dashboard is the new home

| Surface | Meaning and destination |
| --- | --- |
| Current work | One active task with project, stage, runner, connection, model and elapsed time. Open Activity. When idle, show the reason and next known opportunity. Distinguish paused, waiting, no work and missing evidence. |
| Contributions | Rolling **24 hours** by default, with **7 days** and **30 days**. Count confirmed PRs opened, reviews posted and issues filed. Show recent entries with links to History and GitHub. |
| Account capacity | Show each connected subscription once, with weekly and five-hour percentages **remaining**, reserves, next reset, active drain target and reading time. Show connection state for Ollama. Distinguish stale, unknown, unsupported and disconnected. Link to Connections. |
| Projects | Monitored versus total, queued work and a short list of notable projects linking to filtered Projects, Queue or Findings. |
| Needs attention | Actionable exceptions such as missing access, failing checks or an uncertain GitHub write. Give the cause and a direct route to resolve it. Normal schedule waits belong in Activity. |

The period selector changes contributions only. Use confirmed publication time
and deduplicate by upstream repository, object kind and stable GitHub object ID.
Repairs, retries, duplicate project records, private results, ambiguous responses
and human merges do not inflate counts. Keep private work visible in History.
Show unavailable history honestly when evidence has expired.

Build the page from stored, redacted evidence. Opening or refreshing it must
never contact a provider, enqueue work or run a model. Show when each reading
was checked. A new installation should lead to Connect GitHub, Add project and
Configure runner without enabling any of them automatically.

## Where settings belong

| Place | Owns |
| --- | --- |
| Connections | Named GitHub credentials, Codex and Claude subscription logins, external Ollama servers through OpenCode, connection tests and each subscription's selected budget |
| Token Budgets | Reusable weekly and five-hour reserves, [weekly drain timing and target](#budget-rules) |
| Schedules | Reusable time ranges and time zones, including overnight ranges and daylight saving changes |
| Code Runners | Priority order, enabled and paused states, schedule, optional Tasks per turn and a connection and model per type of work |
| Projects | Repository, optional fork, monitoring, workflows, autonomy, allowed runners, checks, GitHub access, independent review and publication choices |
| Settings | GitHub import connection and discovery interval. Discovery operates independently of coding hours. |
| Health | Machine availability, worker qualification, provider readiness and links to redacted diagnostics |

Rename Credentials to **Connections** in the UI. Keep the existing encrypted
credential records and stable IDs. **Code Runner** means a saved profile.
The single authenticated Docker runner is infrastructure. Hide machine identity
in the editor and show it only in diagnostics. Retain the app, PostgreSQL,
runner and isolated worker, the shared queue and **one active task**. Adding
accounts or profiles has no arbitrary product cap and creates no new service.

### A mixed-provider runner

Example only. One profile uses a daily 3–10 AM schedule in
`America/Los_Angeles`. Its saved connections determine the available models.

| Task | Connection | Model |
| --- | --- | --- |
| Fix issues | Ollama · Home | Bonsai 2.5, if installed and qualified |
| Review PRs | Codex · Personal | Astra 6.3 |
| Analyze project | Same as fixes | Inherited Bonsai 2.5 |

Each task can be disabled or use an explicit connection and compatible model.
Review and analysis can inherit both values from fixes. Changing the connection
must clear an incompatible model. Reject dangling inheritance. Preserve the
simple all-Codex case with Sol 6.2 for fixes and Astra 6.3 for reviews and
analysis on one connection. Keep explicit model IDs available where supported.
The example is a fixture, never a migration that changes a real account.

## Project controls and trust

| Mode | Discovery | Agent work | GitHub writes |
| --- | --- | --- | --- |
| **Observe** | Discover and show candidates for enabled workflows | None, including intake and paid probes | None |
| **Private** | Yes | Run approved tasks and keep results in Vibearr | None, including branches and fork pushes |
| **Contribute** | Yes | Same execution controls as Private | Only the specific actions explicitly enabled on this project |

Private means no publication to GitHub. Approved coding providers still
receive the task data they need, and people with UI access can see results.

1. **Monitoring** controls automatic discovery and work. Pausing keeps saved
   choices. All workflows and monitoring start off. Existing manual queue
   behavior remains distinct. Apply project permissions to manual submissions,
   retries and APIs too. Never let an Observe task reach an agent through
   another claim path.
2. **Fix issues**, **Review PRs** and **Analyze project** remain independent.
   For Contribute, show separate default-off permissions to open and maintain
   Vibearr PRs, post review feedback and file verified issues. Turning a
   workflow off removes its write permission. Moving to a lower mode revokes
   writes immediately. Moving back up requires explicit consent again.
   A Contribute workflow without write permission finishes privately.
   Previously private output never publishes retroactively. If an authorized
   write becomes uncertain, preserve the existing reconciliation record.
3. Select **Allowed runners** explicitly per project. Show the resolved providers,
   accounts, models and GitHub targets before saving. No allowed runner means
   no execution. A new runner, a new account on an existing runner or a changed
   Ollama endpoint cannot inherit permission to receive private source.
   Require the operator to confirm the affected project access before dispatch.
4. Keep GitHub import, source read and publication purposes distinct. Preserve
   existing authorized defaults and project overrides. A model fallback must
   never silently change the GitHub author, upstream, fork or publication scope.
   Check execution authority before each dispatch and current write authority
   immediately before each external effect.
5. Preserve [issue eligibility and delivery limits](github-work-selection.md),
   review deduplication, non-draft checks and [verified issue filing](runner-settings.md#optional-github-issue-filing).
   Keep unsupported analysis and unmeasured performance findings private.
   No new languages, validation recipes or automation rules are implied.

## How work gets picked

1. **Choose work in queue order.** Preserve high, normal and low priority,
   verified follow-ups and fair turns between projects. For each item consider
   only profiles the project permits for that task. An unserviceable item
   should not block another eligible item. Keep queue mutations in
   `work_queue/services.py`.
2. **Resolve the whole task before claiming.** Check the project's mode,
   source, approval, validation and delivery rules, then the profile's
   enabled state, pauses, schedule and required connections.
   Verify permissions, worker qualification, model compatibility and fresh
   allowance for the accounts this task actually needs. Include required
   review and decision roles. Ignore accounts used only by unrelated work.
3. **Prefer expiring capacity.** Among eligible profiles for this same item,
   a connection draining its weekly allowance for the selected task takes
   precedence. Apply [runner turns](#runner-turns) among those profiles first.
   Never promote a profile because an unrelated account on it is draining.
   Resume ordinary selection at the target, reset or refill, or when no draining
   profile qualifies for this task. If none qualify at all, record why and
   continue looking.
4. **Claim once.** The app checks the chosen profile, project, work identity,
   permissions and configuration revision again under the existing claim
   transaction. Pin profile, stage connections, model IDs, GitHub purposes,
   source revision and policy. The supervisor owns execution and budget
   checks. The worker receives only the selected stage's temporary access.
5. **Recheck before spending or posting.** Include token-consuming model
   probes, intake, repairs, review and decision prompts. Never move an active
   attempt to a different account. Retain its identity, charges and deadline
   across recovery. A new attempt can select again after safe resolution.
   If a required stage loses authority, hold it under the existing deadline
   or stop safely. Report the reason and reconcile uncertain effects before
   any retry. A frozen or uncertain active attempt still owns the single slot.

### Runner turns

**Tasks per turn** replaces **Task cap per window**. Set it per Code Runner.
Show **Disabled** by default in an empty numeric field. Clearing the field
disables rotation for that profile. The runner's **Enabled** switch stays
independent. Accept only positive whole numbers when a value is present.
Use the displayed priority order, first row first, with stable profile ID
as the tie-breaker.

- **Disabled** means unlimited work while eligible. With all fields blank,
  check priority from the top for each task. The first eligible runner wins.
  Lower rows act as backups and may get no work.
- **A number** gives the runner that many new tasks before offering work to
  the next eligible runner in priority order. Wrap back to the top. With A
  set to 2 and B to 1, the order is **A → A → B → A → A → B**. An unlimited
  runner that gets a turn can keep it while eligible. Set a number on each
  runner that should regularly yield to others.
- Recheck eligibility on every task. Skip unavailable or unauthorized runners
  without waiting or banking missed turns. If only one can run, it continues
  one task at a time. Once its turn is used, try others first on the next task.
  A schedule controls **when** a runner can work. Finishing a turn never
  makes a runner wait for a new schedule window.
- Count a new claim once, even if the task later fails. Checks, prompts,
  repairs, replaying the same claim and recovering an active run consume
  no extra turns. A rejected claim consumes none. Save the rotation position
  and count with the claim so restarts and retries preserve the order.
  Drain work leaves the ordinary rotation in place. Reordering starts the
  next selection from the new top and never moves active work.

### Budget rules

Keep **Weekly drain** visible directly below the reserves in **Token Budgets**.
Show **Drain tokens at** in hours before the weekly reset and **Drain target (%)**
as the weekly balance to keep. Summarize the timing and target in the budget
list, even when drain has yet to start. **Connections** selects a budget and
links back to its editor. Each subscription follows its own reset time.

[Token Budgets concept](images/shared-runner/budgets.png) ·
[Mobile budget editor](images/shared-runner/budgets-mobile.png)

- A budget is a reusable policy. Usage, reset history, cooldowns and the
  drain safeguard belong to the subscription. Profiles sharing one connection
  see the same balance. Reusing a budget on separate accounts never pools
  their balances. Turns belong to profiles. Keep one supervisor polling loop.
- Keep one active connection per verified provider subscription. Check on
  connect, reconnect and restore using the provider's stable account identity.
  Direct duplicate sign-ins to the existing connection. Preserve its budget
  and refill history through renewal. Treat a different account as a new
  connection requiring project authorization. If account identity or policy
  conflicts cannot be resolved, hold the affected selection and explain why.
  Never infer identity from display names or expose account identifiers in
  reports.
- New budgets default to a 24-hour weekly drain with a 5% target. Accept
  1–167 whole hours or **0 hours** to disable drain. When enabled, the target
  can range from **0%** (use the full allowance) to the normal weekly reserve.
  Recheck both balances before each task or prompt. At or below either
  applicable threshold, wait. A running prompt can finish below the target.
  Missing, stale or unsupported readings block budgeted work. No Codex
  allowance check applies to an Ollama-only task without a subscription.
- Preserve the five-hour reserve throughout drain. A new weekly window
  restores normal limits. If the weekly balance rises during a drain while
  the old reset time persists, suppress drain until that original boundary,
  including across restart. A five-hour refill alone does not end weekly drain.
- Drain changes an account's weekly reserve and selection priority. Every
  other required account must still meet its own budget. Schedules, pauses,
  review requirements and GitHub limits always apply, including during drain
  and unlimited turns.

### Fixes and independent review

**Require independent review** is on by default for new projects fixing issues.
The project's **Review PRs** switch controls discovery of incoming PRs only.
The runner's **Review PRs** row supplies the connection and default model for
incoming PRs, required fix reviewers and decision roles. Use fresh read-only
sessions, even when they share the builder's subscription. Preserve compatible
explicit role model overrides. They cannot change the approved account.

Disabling that row disqualifies the profile for any task requiring a reviewer
or decision role, even with optional independent review off. No silent fallback
to the builder. A project can still request reviews of its own fixes while
incoming PR monitoring is off.

For example, Ollama can build a fix, trusted checks can validate the candidate
and Codex can review it. Only the builder repairs it. After a change, rerun
checks and required reviews against the new revision. Honor the existing
repair allowance, including zero and the hard ceiling of two. Count a qualifying
factory review once. Turning off optional independent review can never remove
mandatory code, security, UX, browser or decision gates. Missing approval
evidence blocks publication.

### Connecting provider accounts

Keep the Vibearr interface open on the trusted network. Keep Django admin,
queue APIs, runner authentication and worker control independently protected.
Routine setup must work without visiting admin. Preserve CSRF checks and use
explicit, purpose-specific POST requests for changes. Display a connection's
name, purpose and health. Never return stored tokens to the browser.

Use the provider's supported authorization flow from **Connect**. Bind each
short-lived challenge to the initiating browser session, connection and runner.
Support cancellation and expiry. Keep challenges out of caches and logs.
Prevent account changes from overlapping active work. Keep subscription files
in the existing private runner volume.
No pasted session files, arbitrary terminal, Docker socket or broad grants.
Grant only the selected provider and purpose. Revocation takes effect before
the next use, even if logout or cleanup is still pending.

**Test connection** checks access without starting a model.
Display what passed and what remains unverified. Any acceptance probe that
could spend tokens needs a separate, explicit action and authorization.
Connection health never qualifies a worker boot or enables processing.

## Build order for Sol

Use a dedicated branch named `feature/shared-NN-slug` for each row, using
the number and slug below. These numbers are local to this plan. **Needs**
lists direct dependencies. Prefer finishing the lowest ready MR. Parallelize
only when file and migration ownership are separate.

### A. Make the installation easy to understand

| MR and slug | Needs | Deliver | Acceptance evidence |
| --- | --- | --- | --- |
| 01 · `shell` | — | Update `templates/base.html`, shared icons, favicon variants, dark-only styles and responsive navigation. Remove theme switching. Rename Credentials and Coding Runners in the UI. Keep existing URLs. | All app pages work without signing in. Preserve admin and API protections. Test keyboard access, mobile focus return, old theme preferences, browser color schemes and the V at tab size. Add Dashboard when its route exists in 02. |
| 02 · `dashboard` | 01 | Serve Dashboard at `/`. Keep Projects at `/projects/`. Reuse project summaries, run evidence, publication receipts and gate reports. | Frozen-clock tests cover the three ranges, exact boundaries, retries, private results and uncertain writes. Empty, busy and stale views need no provider calls. Preserve filtered root Queue and Projects bookmarks and old project POST handling. |
| 03 · `workspace` | 02 | Simplify Projects, Queue, Activity, Findings, History and detail pages. Show permissions, wait reason, last successful sync and useful counts. Keep filters, pause, receipt links and advanced settings. | Follow a waiting item to its reason and a contribution back to its evidence. Exercise long private names, pagination, filtered return paths, narrow screens, empty/error states and confirmation dialogs. |
| 04 · `discovery` | — | In `credentials` and `work_queue/import_jobs.py`, default new setups to 15 minutes. Preserve saved intervals including 60 seconds. Skip automatic imports with no eligible monitored work. Retain manual sync, leases, backoff and recovery. | An idle installation creates no empty periodic jobs or log noise. A due scan-only project still runs. Recover an expired job, respect provider backoff and continue publication reconciliation even when discovery is idle. |

### B. Manage accounts without managing containers

| MR and slug | Needs | Deliver | Acceptance evidence |
| --- | --- | --- | --- |
| 05 · `connections` | 01, 04 | Keep Connections accessible without login, using existing credential IDs. Add scoped grants, usage links, a free connection check, GitHub permission feedback and external Ollama model selection. | Reject cross-site form submissions and expired or wrong-purpose grants. Stored secrets stay out of HTML, logs and diagnostics. Test cannot post, start inference, change endpoints or install a model. |
| 06 · `browser-login` | 05 | Bridge Connect, Reconnect, Cancel and Disconnect to the existing managed Codex and Claude authorization flows over the authenticated runner channel. Keep CLI recovery available. | Test provider success, denial, expiry, replay, second browser, runner restart, wrong account and concurrent work with fixtures. A failed reconnect cannot replace a good login or resurrect a revoked one. |
| 07 · `account-budgets` | 06 | Move budget selection to each subscription connection. Keep the shared [weekly drain controls](#budget-rules) in Token Budgets and preserve schedule ranges. Adapt configuration, live usage, durable drain history and redacted reports. | Two profiles using one account see one reserve and refill history. Verify the editor on desktop and mobile, including 0 hours versus 0% target. Test duplicate sign-ins, concurrent reconnect, conflicting migrations, isolated budget checks, equality, stale data, early refill and restart. |

### C. Make permission changes safe before expanding dispatch

| MR and slug | Needs | Deliver | Acceptance evidence |
| --- | --- | --- | --- |
| 08 · `project-access` | 03, 05 | Add project modes, allowed profiles and explicit write choices. Show effective source recipients and publication destinations. Enforce them in discovery, claims, grants, active gates, delivery, follow-ups and APIs. Hold private fixes until 09. | Observe makes zero model calls. Private reviews and scans need no writer. Escalating a mode never posts an old result. Revoking access during work stops the next protected action. A new account cannot see an existing project. |
| 09 · `private-fixes` | 08 | Let issue intake, implementation and trusted validation finish privately, with a redacted diff, checks and outcome in History using existing artifact retention. Finish cleanly without a delivery intent. | With only read access, a supported fixture produces a reviewable private change and releases the slot. No branch push, PR, comment, issue, publication grant or false contribution. Exercise failure, retry, expiry and redaction. |
| 10 · `shared-runner` | 07, 09 | Allow multiple profiles on the existing supervisor. Remove identity from the editor. Add priority ordering with drag and keyboard controls. Replace window caps with [optional turns](#runner-turns) across forms, API, configuration, claims and gates. | Race two claims and restart mid-turn. Only one task runs. Test unlimited priority, mixed and numeric turns, skipped runners, wraparound, drain, reorder, invalid values, stale revisions and forged profile IDs. |
| 11 · `task-models` | 10 | Resolve a connection and model for each workflow through the form, API, preflight, snapshot, budget checks, worker dispatch and history. Allow disabled rows and inheritance. Preserve incoming review and analysis isolation. | Build with Ollama, review incoming PRs with Codex and inherit analysis. Verify only the selected account is exposed. A Codex reserve blocks that review while independent Ollama work proceeds. Hold mixed-provider fix reviews until 12. |
| 12 · `fix-review` | 11 | Add the project review choice and route required reviewers and decision roles through the approved review connection. Keep builder and reviewer sessions isolated and bind all evidence to the same candidate. | Exercise build, rejection, bounded repair, fresh verification and successful review. Test an unavailable reviewer, budget loss, exhausted repairs, stale evidence and restart. Turning off optional review and disabling the route cannot bypass a required role. |

### D. Explain behavior and prove the upgrade

| MR and slug | Needs | Deliver | Acceptance evidence |
| --- | --- | --- | --- |
| 13 · `diagnostics` | 12 | Complete Dashboard, Activity, History and Health using saved decisions and account readings. Show why a runner won, why another waited, which account ran each stage and when eligibility can change. | Distinguish priority, turn changes, schedule, reserve, drain, missing access, stale usage, failed checks and uncertain publication. A shared account appears once. Verify redaction and usable states with zero, one and many profiles. |
| 14 · `qualification` | 13 | Rewrite `README.md`, audit every guide and refresh screenshots. Follow the documented clean install and upgrade with ten synthetic projects, multiple profiles, shared subscriptions and an external Ollama fixture. | Pass the [documentation checks](#readme-and-documentation) and full disposable Docker suite, including restore and worker proof. Reconcile contributions against fixture GitHub events. Prove no unexpected model calls, cross-project access, duplicate publication, lost queue turn or automated merge. |

### Parallel work

Start **01 and 04 together**. As soon as a branch is ready, a fresh Sol agent
can review it while another Sol agent implements or tests independent work.
Each MR has its own branch, isolated workspace and disposable Docker resources.

| Work that can overlap | When to start |
| --- | --- |
| 01 → 02 → 03 alongside 04 → 05 | Start 02 after 01. Start 05 after both 01 and 04. Dashboard work can continue while Connections takes shape. |
| 06 → 07 alongside 08 → 09 | Agree on connection identity in 05. Start 06 after 05 and 08 after both 03 and 05. Coordinate changes to permissions, migrations and claim handling. |
| 10 → 11 → 12 → 13 → 14 | Start 10 after 07 and 09. Keep these changes in order. Overlap independent reviews, browser checks, upgrade rehearsals and documentation verification where useful. |

Astra assigns one owner for each shared file or migration sequence. Resolve
overlap before parallel edits. Stack a dependent branch on a reviewed commit
when useful. Prioritize finishing open MRs. A blocked MR holds
its dependents while unrelated work can continue.

### README and documentation

**Every MR** updates the instructions, examples and screenshots affected by
its changes. Describe only behavior available on that branch. For example,
MR 04 should distinguish the scheduler's internal wake-up cycle from the
configured GitHub sync interval, including the new default and saved values.

**MR 14** owns the final documentation pass. Sol writes the updates. A fresh
reviewer verifies them against the release candidate before Astra signs off.

1. Rewrite `README.md` for someone deciding whether to install Vibearr.
   Lead with the V, a real Dashboard screenshot, the three workflows and
   human-only merging. Put the trusted-network warning before startup.
   Walk through Docker setup, connecting GitHub, adding a project in Observe
   and checking discovery with processing disabled. Explain what Private and
   Contribute allow. Link to detailed setup, qualification and troubleshooting.
2. Review every page under `docs/`. Correct stale names, routes, defaults,
   commands, examples and diagrams. Check the product overview, architecture,
   connections, GitHub permissions, runner and API guides, schedules, budgets,
   review routing, upgrades, recovery and release status. Consolidate duplicate
   instructions. Label historical plans and retain their original evidence.
3. Replace obsolete screenshots in active guides with Docker Chromium captures
   of the implemented UI using synthetic data. Keep design mockups in the plan.
   Verify links, anchors and images, including links from the README.
4. Have the reviewer follow the quick start on an empty disposable stack
   using fixtures. Confirm the first sync, zero model calls and zero GitHub
   writes. Check upgrade and recovery instructions separately. Record what
   was verified and any steps that still need live acceptance in the MR.

## Implementation notes for the lead and Sol

### Reuse the existing boundaries

In MR 01, update `work_queue/browser_operations.py`, `deploy/docker/browser.py`
and the app's capture checks in `vibearr_runner/browser_receipts.py` alongside
the shared shell. Test both browser color preferences on desktop and mobile.
Record the requested preference separately from the actual dark rendering.
Preserve source and image binding, reject missing or duplicate captures and
keep the worker's multi-theme checks for other projects intact.

| Area | Start here | Keep intact |
| --- | --- | --- |
| Dashboard and workspace | `projects/urls.py`, `projects/views.py`, `projects/overview.py`, `runner_control/plan_presentation.py`, `templates/base.html` | Filtered links, current receipts, redaction and bounded queries. Root Queue parameters already include `q`, `status`, `project` and `priority`. Project filters include `search`, `workflow` and `view`. |
| Connections | `credentials/`, `runner_control/secrets.py`, `vibearr_executor/managed_login.py` | Exact preflight grants, per-login storage, provider allowlists, execution lock and purpose-specific secret retrieval |
| Scheduling | `work_queue/services.py`, `work_queue/import_jobs.py`, `work_queue/tasks.py`, `vibearr_runner/controller.py` and `gates.py` | Queue ordering, import leases, provider backoff, pause, maintenance drain and original runtime deadlines |
| Configuration and claims | `runner_control/settings_models.py`, `settings_forms.py`, `configuration.py`, `native_services.py` and `services.py` | Locked revisions, effective project overrides, ownership checks and immutable run history |
| Task execution | `vibearr_runner/native_preflight.py`, `native_review.py`, `native_analysis.py`, `factory_*` and `vibearr_executor/` | Worker boot proofs, ephemeral credential access, isolated reviewer input, trusted validation and builder-only edits |
| Reporting and delivery | `runner_control/gate_api.py`, `gate_models.py`, `publication_services.py`, `review_feedback.py`, `issue_filing.py` | Idempotency, original operation IDs, current credentials, confirmation and reconciliation before retry |

Today `RunnerSettings.identity` and `RunnerGateEvidence.runner` each assume
one record per machine. `runner_settings()` picks one configuration, and
`review_configuration_snapshot()` substitutes a model while retaining the
implementation account. Change these assumptions together with their consumers.
Reject incompatible machine payloads safely during an upgrade. Never select
the first matching profile as an implicit fallback. Avoid a new scheduler,
general workflow engine, client framework or parallel configuration store.

### Migration and recovery

- Each schema-changing MR includes its migration and tests against populated
  data. Preserve existing connections, login directories, revocations, grants,
  schedules, budgets, historical task counts, active-work fences, disabled
  states, project choices, explicit task models and immutable evidence. Keep a
  lone assigned profile first. Never auto-enable dormant or unassigned profiles.
- Transfer unambiguous permissions and policy assignments exactly. If
  legacy identity assignments, multiple budgets on a single account,
  project overrides or publication choices cannot be represented safely,
  block only the affected work and explain the required choice. Never assume
  the most permissive setting. Avoid duplicate budget history when the
  provider identifies the same account behind two connections.
- Exercise the existing all-Codex profile as an upgrade fixture with Sol 6.2,
  Astra 6.3, Pacific mornings, 40% weekly and 0% five-hour reserves, 24-hour
  drain to 5%, one task per window and processing disabled. Verify the saved
  60-second sync interval survives. Do not configure the real installation.
- In MR 10, retire `tasks_per_window` and the `window_limit` gate. Start
  with **Tasks per turn** disabled. A former cap of one could now allow a
  full morning of work. Explain this change before processing resumes on
  upgrade. Keep processing off until the operator resumes it. Retain old
  evidence without treating past window counts as turns.
- Before an authorized upgrade, drain execution and take a quiesced backup.
  Verify [restore](docker-operations.md#restore-into-a-separate-project) into
  a separate empty project with processing off. Resolve uncertain operations
  and requalify before resuming. Never restart an unknown operation from
  scratch or roll old images over an incompatible database.

### Minimum acceptance scenarios

| Given | Expected result |
| --- | --- |
| Priority 1 is always-on Ollama. Priority 2 is approved Codex with 18% left, 8 hours to reset, target 5%, and five-hour headroom. | For the same eligible task Codex wins during drain. At 5%, or on a detected refill, evaluate normal priority again. A paused or disallowed account never wins. |
| Codex reports 35%, then 100% with the old reset time, then 40%. | End drain at refill. With a 40% normal reserve the final reading blocks new Codex prompts. Restarting cannot undo this safeguard. |
| One runner has a 3–10 AM schedule. It finishes a task at 3:05 AM. | It can start the next eligible task immediately with turns disabled or set to 1. No new claim at 10 AM. |
| A and B use the default. A is unavailable for one task. | A wins while eligible, B handles that task, then A gets first choice again. |
| A takes two tasks per turn and B takes one. The supervisor restarts after A's first claim. | The next choices are A, B, A, A, B. Replaying the first claim consumes no additional turn. If B is unavailable, A keeps working. |
| Two requests race using different approved profiles from the same candidate page. The winner's response is lost. | One database slot and one turn advance commit. Replay recovers the same UUID and profile. An uncommitted UUID can be sealed empty without assigning work. |
| A profile is paused, its credential is rotated, or the queued source changes after preflight. | The old selection cannot claim. A revoked or replaced grant cannot authorize more provider work. An owned attempt retains its pinned recipient and slot while it reconciles. |
| The caller provides another identity's profile ID or a draining connection unrelated to the selected item. | Configuration and candidate responses stay within the caller's approvals. The claim rejects an unavailable pairing. The supervisor never launches a provider without eligible task authority. |
| Every profile for the first candidate page is unavailable, while a later page has eligible work. | Selection advances through the same queue revision and can claim the later item without advancing a skipped turn. |
| A takes two tasks per turn. B has unlimited turns. Both are eligible. | A takes two, then B keeps working until it becomes ineligible or drain takes precedence. Set B to a number for regular rotation. |
| Two profiles share a login. An unrelated login expires. | One allowance history, independent runner turns and no blockage from the expired account unless its stage is required. |
| A private repository permits one runner. An operator points its review row at a different server. | No source goes to that server until access is confirmed. A queued or active attempt cannot silently change its recipient. |
| A private fix requires Astra and only Ollama is available. | Before claim, try another fully approved runner or leave the task waiting. If authority is lost afterwards, withhold delivery and apply existing recovery limits. |
| GitHub accepts a PR and the response is lost. | Reconcile the same operation. Until confirmed, show uncertainty. On confirmation count one contribution and keep human merge control. |

### Review and release

When the owner starts this plan, **GPT-6.3 Astra** leads the work, manages
the GitHub PRs for this repository, reviews each final change personally,
handles authorized merges and performs one final deployment. These are
operator actions for developing Vibearr. Vibearr itself never merges or
enables auto-merge on any project.

1. **Scope.** Astra assigns the smallest change that meets each row's
   acceptance criteria. **GPT-6.2 Sol** implements the feature, migrations,
   tests, documentation and mockups. Use high effort by default and xhigh
   for difficult changes or reviews.
2. **Open and review.** Astra opens one PR per MR with its scope, dependencies,
   validation results, upgrade steps and relevant screenshots. A fresh Sol
   reviewer checks the full diff and tests independently of the author.
   Run focused reviews in parallel for sensitive permissions, credentials,
   migration, recovery or UX changes. Sol fixes findings and reruns affected
   checks. The reviewer verifies the fixes.
3. **Final review.** Astra checks the complete resulting diff, behavior,
   regression risks and evidence against the acceptance criteria. Return
   deficiencies to Sol. Repeat review and validation on changed code.
   Only Astra can record a final pass.
4. **Merge in dependency order.** Astra integrates one reviewed PR at a time.
   Check the current base and head, independent review and required CI before
   merging. If the base moved, validate the integrated result and review
   changes from rebasing or resolving conflicts. Honor branch protections and
   any required human approvals. Never bypass checks or enable auto-merge.
5. **Deploy once.** After all 14 MRs land, qualify the exact final `main`
   revision. Follow [drain, backup and upgrade](docker-operations.md#drain-backup-and-upgrade)
   on the designated installation. Verify migrations, all four services,
   worker qualification, saved configuration and the Dashboard. Report the
   deployed commit, health, backup and recovery point, and any outstanding
   live acceptance. If verification fails, keep processing off and follow
   the recovery procedure with matching data and images.

Create `docs/shared-runner-progress.md` when implementation starts. Astra
records each branch, PR, reviewed and merged commits, dependencies, checks,
screenshots, reviews, limitations and resume point. Use Pending, In Progress,
Sol Review, Remediation, Astra Final Review, Done and Blocked. Mark Done
only after final approval and merge. Track final deployment separately.

For this development effort, check available five-hour, weekly and explicit
goal allowances before each MR or additional agent, after substantial reviews
and periodically during work. If any shows **40% remaining or less**, stop
new work, safely pause agents, save progress and report the blocker. Wait for
the owner to resume. Disclose unavailable readings. Context space and
Vibearr's runtime budgets are separate from this reserve.

Follow [AGENTS.md](../AGENTS.md) and [Docker validation](docker-operations.md#development-and-ci).
Use disposable environments and controlled fixtures. For each MR run relevant
positive and negative tests, migration drift, Django checks, lint and types.
For visible changes verify the dark interface on phone and desktop layouts in
Docker Chromium, including empty and failure states, and attach screenshots.
Use `bash deploy/docker/checks.sh boundary` for affected isolation paths,
`bash deploy/docker/checks.sh operations` for browser and recovery paths,
and `bash test.sh` for full qualification.

Planning and mockup work never starts implementation, publishes PRs or
deploys the application. Keep provider sessions, paid [live acceptance](vibearr-mvp.md)
and activity on monitored projects separately authorized. Keep live processing
disabled until the selected worker, connections and models pass acceptance.
