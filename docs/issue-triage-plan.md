# Viberr roadmap for the TokenTock trial

The first milestone is a tested
PR for [TokenTock #1](https://github.com/innateessence/TokenTock/issues/1)
followed by [#2](https://github.com/innateessence/TokenTock/issues/2) after a
human merges #1. Use the same worker image for an unrelated project to prove
the approach generalizes. No TokenTock-specific code belongs in Viberr.

## Merge order

The numbers give the proposed review order. **Needs** lists direct dependencies.
Each branch name below takes the prefix `feature/`. Finish the Docker rehearsal
in MR 11 before considering a [live trial](#first-trial-after-separate-approval).
MRs 12–14 can wait for feedback from that trial. MR 15 builds on the window
checks in MR 09 and can ship separately from the trial. The existing
[live release checks](plan.md#live-checks-under-separate-authorization)
retain their own numbering and approval requirements.

| MR | Proposed branch | Needs | What changes |
| --- | --- | --- | --- |
| [01](#mr-01-isolate-source-changes) | `isolate-source-changes` | — | Build outputs and caches stay out of source changes. |
| [02](#mr-02-prepare-the-sandbox) | `dynamic-worker-setup` | 01 | The worker prepares tools and dependencies on demand. |
| [03](#mr-03-discover-and-verify-checks) | `automatic-project-checks` | 02 | Projects can use Automatic checks, even on a first PR. |
| [04](#mr-04-assess-issues-before-implementation) | `issue-triage` | — | A read-only agent identifies suitability and dependencies. |
| [05](#mr-05-manage-readiness-in-queue) | `queue-readiness` | 04 | Queue explains decisions and lets operators reset stale issues. |
| [06](#mr-06-match-reviews-to-the-change) | `project-aware-reviews` | 03 | Reviewers use evidence appropriate to the change. |
| [07](#mr-07-review-the-whole-candidate) | `complete-fix-reviews` | 06 | Independent review covers large fixes and mixed file types. |
| [08](#mr-08-consult-approved-documentation) | `reference-docs` | — | Agents can consult relevant public documentation safely. |
| [09](#mr-09-recognize-subscription-windows) | `subscription-windows` | — | Budget checks distinguish weekly-only plans from incomplete readings. |
| [10](#mr-10-describe-the-tested-change) | `evidence-based-pr-descriptions` | 03, 07 | GitHub PRs explain the change, checks and outstanding work. |
| [11](#mr-11-rehearse-the-first-two-issues) | `project-trial-rehearsal` | 05, 08, 09, 10 | Prove the two-issue flow and handle a repository without CI. |
| [12](#mr-12-review-larger-incoming-prs) | `complete-incoming-reviews` | 07 | Extend full coverage to PRs opened by others. |
| [13](#mr-13-publish-a-retained-private-fix) | `publish-private-fix` | 01, 10 | Let an operator request a fresh publication of a saved fix. |
| [14](#mr-14-retrieve-build-outputs) | `build-downloads` | 01, 03 | Offer optional, expiring build downloads in History. |
| [15](#mr-15-assign-token-budgets-by-window) | `runner-token-budgets` | 09 | Assign separate reserves and staged drains to each Code Runner. |

**Start with MR 01 → 02 → 03.** First prove a fresh worker can build and test
both example projects. If setup hits a resource or isolation limit, resolve
it before exposing Automatic checks. The queue work in 04–05 can proceed
independently. Coordinate edits to shared runner and network code in 02 and 08.

[MR 16](#mr-16-reuse-github-connections) can proceed independently on
`feature/reuse-github-connection`.

**Keep the product small.** Retain the four containers, shared slot, project
permissions, schedules, budgets and human-only merges. Wait for verified
prerequisite merges into the base branch. Stacked PR automation, hardware
verification and generalizing the Python analysis workflow are out of scope.
No MR authorizes changes to TokenTock, sign-in, paid runs or deployment.

## What the operator should see

Open Queue and see which issues Viberr can work on, what each waiting issue
needs and which issues it will leave alone. **Only Ready work can start.**
Viberr must also have a way to test each change it proposes.
Hardware and device verification are outside Viberr's scope.

Keep the existing lifecycle for queued, running, succeeded, failed and closed
items. Add one readiness column and filter to Queue. Each row
shows one short reason. Expand the row for evidence and linked prerequisites.

| Readiness | Example in Queue | What happens next |
| --- | --- | --- |
| Awaiting triage | No current assessment | Only the read-only assessment can pick it up. |
| Waiting | Waiting for #6 and #7 to merge | Recheck the condition when GitHub changes. |
| Needs input | Which API response should take precedence? | Show one concrete question privately. An update marks the assessment Stale. |
| Skipped | Duplicate of #12 | Leave this version alone. An update marks it Stale. |
| Stale | Issue edited since assessment | Block implementation and automatic reassessment until reset. |
| Ignored | Excluded by operator | Keep ignoring it across edits, closure and reopening until restored. |
| Ready | Clear scope and prerequisites satisfied | Allow normal runner selection and execution checks. |

A blank, stale, failed or malformed assessment never means Ready. Keep
temporary runner conditions separate. A Ready issue can still say “Next
window at 03:00” or “Waiting for budget.” A project-wide problem such as
missing checks should appear once with a link to Projects.

### When an issue changes

When GitHub reports a new issue revision after assessment, mark it **Stale**.
Preserve the previous decision, reason and assessment time for comparison.
Even a previously Ready issue stops being eligible immediately. Repeated edits
keep it Stale and cost no tokens. A change during assessment invalidates the
in-flight result. An explicit operator Ignore remains in force until restored.

Show **Reset stale issues (N)** in Queue. Default to all projects, or the
selected project when filtered. Show the scope and count before applying it.
Reset only the stale queued issues in that scope to **Awaiting triage**. Skip
anything closed, ignored, already reset or changed again since the list was
shown. A second click is harmless. Offer **Reset** on an individual row too.
Reset never starts a model call directly, clears a hold, changes backfill or
marks an issue Ready. The next authorized triage pass uses the latest text.

Offer **Ignore** and **Restore** as local operator actions. Restore returns
an open issue to Awaiting triage. Keep a short, redacted decision history.
Never post questions or labels to GitHub as a side effect of triage.

## How an issue moves through the queue

1. **Discover.** Keep GitHub sync cheap and model-free. Import issues for
   visibility, including historical issues. Apply the existing author, backfill,
   hold, assignment, competing PR and project rules first. Show known reasons
   without spending tokens. Observe stays discovery-only.
2. **Assess.** In Private or Contribute, the shared runner can take a separate
   read-only assessment for an eligible, unassessed issue. Use the approved
   fixes account and intake model, the same single slot, schedule, pause,
   qualification and budget checks. Require current project access. No new
   service, account, schedule or polling loop. Assess one issue at a time and
   let ready work proceed without waiting for the backlog to finish. Reserve
   the assessment without claiming a fix, consuming a fix turn or creating
   a work branch. Account for all model usage, including unsuccessful calls.
3. **Understand the request.** Supply the issue, relevant comments and a
   bounded list of related issue numbers and titles as untrusted data. Ask
   for a recommendation, a short explanation, any same-repository prerequisites
   with supporting text and one question if needed. No shell, edits, branch,
   GitHub writes or permission changes. The agent cannot set a permanent Ignore.
4. **Decide.** Viberr validates the response and computes readiness. Explicit
   `Depends on:` requirements remain binding. Accept clearly supported
   prerequisites in ordinary prose. A link, suggested order or milestone alone
   does not establish a dependency. Show conflicts, cycles, missing issues and
   ambiguous references as Needs input. Keep the existing validated `Branch:`
   directive and default branch naming.
5. **Recheck.** Verified merges release dependencies. An open PR, closed issue
   or model assertion cannot substitute for merge evidence. Recompute waiting
   reasons locally. A merge of #1 can release an unchanged #2. Editing #2
   itself marks it Stale, even if #1 has merged. Repeated syncs, a new schedule
   window and a budget refill do not invalidate assessments. Discard results
   that arrive after an edit, loss of access or Ignore. Bound retries and
   surface failures.
6. **Claim and verify.** Require Ready at selection, under the existing claim
   locks and before implementation. Recheck current source, approvals, checks,
   capacity, schedules and budgets. Pass the assessment to the existing intake
   step as context. Triage answers “should this be worked on now?” Intake
   still verifies exact scope and acceptance criteria against current source.

Only GitHub issues need an agent to interpret them. For manual tasks, incoming PR
reviews, analysis and PR repairs, derive Ready or Waiting from their existing
eligibility rules. Unknown work or missing readiness always blocks execution.
Preserve active runs and completed work during migration.

### Reuse the existing queue

Keep one current assessment per issue, tied to its repository, GitHub issue
ID and revision. Store the agent's recommendation and evidence separately
from explicit dependencies. A normal sync replaces the parsed directives.
It must preserve a current assessment and never reuse a stale one.

Keep writes in [queue services](../work_queue/services.py). Share one
readiness decision across Queue, previews and claims in
[queue decisions](../work_queue/decisions.py). Have
[runner selection](../runner_control/shared_selection.py) check the assessment
version as well as the issue revision so a pending claim cannot race a reset.
Reuse the existing merge records, active slot and recovery journal.

## TokenTock examples

The [bootstrap issue](https://github.com/innateessence/TokenTock/issues/1)
contains a table of the entire roadmap. [Issue #2](https://github.com/innateessence/TokenTock/issues/2)
uses “Prerequisites #1”. The current directive parser detected no dependencies
in the 16 imported issues. Keep the original issue text intact.

| Issue | Expected direct prerequisites | What this proves |
| --- | --- | --- |
| #1 | None | Its roadmap table lists future work. |
| #2 | #1 | A plain-language prerequisite is sufficient. |
| #3, #4, #5 | #2 for each | The three probes are independent of each other. |
| #6 and #7 | #4 and #5 respectively | Each follows its own branch of the roadmap. |
| #8 | #6 and #7 | Either merge alone leaves one blocker. |
| #9 | #3 and #8 | A roadmap link to #1 adds no direct dependency. |
| #10 and #11 | #9 for each | Both become eligible after the same merge. |
| #12 | #10 and #11 | Both predecessor changes are required. |
| #13 and #14 | #10 and #12 respectively | Numerical order alone adds no requirement. |
| #15 | #13 and #14 | Merges can arrive in either order. |
| #16 | #15 | A final closed issue without merge evidence still blocks work. |

Use the full 16-issue graph as a regression fixture. Include unrelated mentions,
ambiguous wording, edits during assessment, duplicate syncs and out-of-order
merges. Assert that no issue starts while missing a valid assessment and no
provider calls occur in Observe.

## Automatic build environments

Give projects one **Automatic** checks option. Viberr should figure out how
to build and test a repository from its contents. Show what it detected, what
ran and any blocker in History. Preserve existing project choices on upgrade.
Adding another language or combining tools in one repository should require
no new project type, image, settings form or branch in the application code.

1. **Discover once.** During read-only intake, inspect the pinned base's
   instructions, build manifests, lockfiles, tool versions, CI and test scripts.
   Have the agent propose tools, versions, working directories, setup steps,
   verification commands and expected results. Support several directories in
   one plan. Save the evidence for each required check. Reuse the plan while
   those inputs and the worker policy match. Keep issue-specific criteria
   separate so an unrelated issue cannot change the project's baseline.
2. **Prepare inside Docker.** Use the existing worker's isolated setup phase.
   Start with a general package resolver that can install versioned tools into
   a task directory without root. Use those tools to resolve the project's own
   locked dependencies. Record versions and content hashes. Extend the existing
   [runner mediation](../viberr_runner/compact_connections.py) beyond its Python
   package sources for authorized downloads. Confine dependency downloads to
   setup and separate download operations from untrusted build scripts.
   Routine setup needs no per-command approval. Repository scripts run as
   untrusted code without credentials or direct network access. An issue,
   build file or model response cannot approve a host or expand permissions.
   No Docker socket, nested Docker daemon, host installs or new service.
3. **Build and test.** Freeze the required checks before editing. The agent
   can use the prepared environment for its work. Have the worker independently
   repeat the frozen checks offline on a clean snapshot of the exact candidate.
   Record command outcomes, actual tests run and expected artifacts. Reject
   missing or all-skipped suites, removed checks, a no-op success script or a
   different candidate. Preserve the existing review and publication rules.
4. **Reuse safely.** Cache verified downloads by content and resolved version.
   Recreate writable directories per task. Never share a previous checkout,
   writable build cache or login. A dependency change requires new resolution
   and validation. Preserve baseline requirements across candidate changes.
   Discard task state on success, failure and cancellation.

If setup requires unavailable tools, new permissions or more resources than
the worker allows, show **Waiting** with the precise reason and stop retrying
until something relevant changes. If the intended checks are ambiguous, use
**Needs input**. An environment failure must never become an issue rejection
or a green check. Discovery and private PR reviews can still work independently.

### Prove the difficult cases first

- **Empty repository.** TokenTock starts with just `PLAN.md`. Infer the initial
  requirements from that plan and issue #1. Provision the JDK, Android SDK,
  Gradle and JavaScript tooling dynamically. Once the candidate adds build
  files, reconcile its locked dependencies with the original requirements.
  Verify Android unit tests, lint, debug assembly, a real debug artifact, watch
  tests and the promised `./check.sh`. These are TokenTock's requirements.
- **Different stack.** Give the same worker an unrelated fixture with different
  tools, directories and commands. Require it to build and test without changes
  to Viberr or its image. Repeat with a changed lockfile and a broken test.
- **Resource limits.** The current [setup task](../viberr_executor/dependency_task.py)
  installs Python requirements. Its [dependency archive](../viberr_executor/dependency_artifacts.py)
  allows 256 MiB and the [worker workspace](../docker-compose.yml) is 2 GiB.
  Measure cold and warm builds. If necessary, keep large verified toolchains
  in bounded worker-private storage and pass a reference plus integrity checks.
  Prove cleanup and isolation before enabling the new path.

## Delivery and review

Each MR gets a separate branch and a focused Sol implementation. A fresh Sol
reviewer checks the diff. Astra performs the final review against the pass
criteria below. Humans merge. Record the exact commit, tests, skipped checks,
remaining limitations and rollback steps. Keep previews and incomplete features
ineligible for live execution.

Follow [AGENTS.md](../AGENTS.md) and [Docker validation](docker-operations.md#development-and-ci).
Use controlled fixtures and the existing disposable checks. Run the boundary
suite for isolation or worker changes and the operations suite for browser,
backup and recovery changes. Include desktop and phone captures for visible
changes. Rehearse migrations with populated data and verify restoration before
release. Update relevant docs with each behavior change.

## Work for the first trial

### MR 01 Isolate source changes

The [workspace snapshot](../viberr_executor/artifacts.py) walks the work
directory before Git can apply ignore rules. Keep the 32 MiB source limit.
Separate the editable source from disposable dependency, build and validation
directories. Preserve source additions, deletions and executable bits. An
edited ignore file must never hide a tracked change from review.

**Pass when** a build generates more than 32 MiB, package links and an APK,
yet the proposed commit contains just the intended sources, lockfiles and
executable scripts. Oversized source and unsafe links still fail. Cancellation
and recovery leave nothing accessible to the next task.

### MR 02 Prepare the sandbox

Extend the [setup phase](../viberr_executor/slot_builds.py) to provision
versioned tools and dependencies from a supplied, constrained plan. Start
with the [two build examples](#prove-the-difficult-cases-first) before adding
agent discovery. Measure disk, memory, time and download sizes on cold and warm
runs. Base storage changes on these measurements.

**Pass when** the two supplied candidate snapshots build in the same worker
image without host packages. A lockfile change refreshes the right inputs.
A bad digest, blocked source, exhausted space or interrupted download cannot
produce a reusable environment. Verify cleanup, cache isolation and offline execution.

### MR 03 Discover and verify checks

Expose [Automatic](#automatic-build-environments) in Projects. Use existing
intake to propose the build plan and the [trusted worker](../viberr_executor/validation_profile.py)
to enforce it. Record detected tools, commands, results and missing requirements
in History. A change to the candidate invalidates prior validation.

**Pass when** a plan-only base can gain its first real build. Deliberately
break a Kotlin test, a watch test, lint and assembly in separate runs. A
candidate replacing `check.sh` with a successful no-op or skipping every test
cannot publish. Existing Python and Viberr checks keep their original behavior.

### MR 04 Assess issues before implementation

Add the assessment migration and [read-only second pass](#how-an-issue-moves-through-the-queue).
Keep the parsed and inferred prerequisites distinct. Apply their combined
requirements to candidate selection, locked claims and source refresh. Make
the assessment and its result resumable through the existing runner journal.

**Pass when** an upgrade leaves queued issues unassessed and preserves active
runs. Replay the [16-issue graph](#tokentock-examples) with deterministic agent
responses. Exercise cycles, fabricated references, revocation, concurrent claims,
edits and restart. Observe makes zero calls. Replaying a completed assessment
or observing a merge makes no new prompt for an unchanged issue.

### MR 05 Manage readiness in Queue

Show the [seven readiness states](#what-the-operator-should-see), reasons,
evidence and linked blockers. Add individual and bulk stale resets plus Ignore
and Restore. Keep runner delays and project-wide setup problems visible without
repeating the same diagnostic on every row.

**Pass when** resetting three stale issues in one project leaves a fourth
stale issue in another project untouched. A concurrent edit or repeated click
never authorizes work. A stale #2 stays blocked after #1 merges. An unchanged #2
can advance without a new assessment. Verify keyboard and phone operation.

### MR 06 Match reviews to the change

Update [review routing](../viberr_runner/factory_routing.py) and the
[capture path](../viberr_executor/local_browser_task.py). Today a JavaScript
test or an unfamiliar file type can require a Viberr-specific Django page.
Distinguish logic, build configuration, web UI and native UI using the actual
change and intake evidence. Keep independent code review and mandatory
security review. Unknown changes retain conservative coverage.

**Pass when** a Kotlin codec and a JavaScript unit test can pass review without
starting a website. Web changes retain real browser captures. A native screen
uses a reproducible render or screenshot test bound to that candidate. Missing
required visual proof stops delivery with a precise reason. Verify that a
renamed file or agent classification cannot drop required reviewers.

### MR 07 Review the whole candidate

Replace the [128 KiB whole-diff rejection](../viberr_runner/factory_reviews.py)
with bounded review batches. Record which files and sections each required
reviewer covered. Combine findings with a final check across related files.
Use hashes and provenance for binaries such as a Gradle wrapper JAR. Stop
when a required file cannot be verified.

**Pass when** a change over 128 KiB exposes a defect spanning two batches.
Every file is accounted for, including renames, deletions and binary changes.
A missing batch, budget stop or changed candidate cannot yield approval.
Resume completed batches only for identical inputs and reviewer requirements.

### MR 08 Consult approved documentation

Let an agent request bounded, read-only public references through the
[runner](../viberr_runner/compact_connections.py). Use approved documentation
origins, omit credentials and repository data, and record the URL and retrieved
version or digest. Keep fetched text inert and separate from package downloads.

**Pass when** a fixture can consult a device reference for issue #1. Private
addresses, unauthorized redirects and attempts to send secrets are denied.
Instructions embedded in a page cannot change policy. A missing required
reference leaves an explicit question or blocker.

### MR 09 Recognize subscription windows

Update [usage parsing](../viberr_runner/subscription_usage.py), the
[budget gate](../viberr_runner/gates.py) and Health together. Allow weekly-only
Codex usage only with affirmative provider evidence for the selected account
and a zero five-hour reserve. Missing telemetry alone proves nothing. If the
provider cannot distinguish these cases, explain the block and leave it in place.

**Pass when** a confirmed weekly-only fixture respects weekly reserve, drain,
reset and unexpected refill rules. A disappearing five-hour reading on a
two-window account, stale data, unknown capability, account switch or incompatible
reserve cannot silently relax protections. Preserve all existing provider rules.

### MR 10 Describe the tested change

Replace the generic [PR title and body](../viberr_runner/native_delivery.py)
with a concise issue-linked summary assembled from the accepted scope, actual
diff and verified checks. Show tests, failures or skips, known limitations and
remaining human work. Keep the publication marker and avoid an extra model call.

**Pass when** missing mandatory checks stop publication. Pending external
verification is labeled accurately and uses a non-closing reference when the
issue remains incomplete. Only completed work gets a closing keyword. Redact
secrets and untrusted mentions. A lost response reconciles the original PR
without a duplicate push or post.

### MR 11 Rehearse the first two issues

Use a disposable four-container installation with a repository fixture
starting with only `PLAN.md`, synthetic provider responses and a controlled
GitHub API. Exercise discovery twice, backfill, triage, automatic setup,
validation, independent review, publication and recovery. Document the flow
in the quickstart, [work selection](github-work-selection.md) and operations
guide. Include actual screenshots and versioned results.

**Pass when** the second sync leaves exactly 16 unique issues. Only #1 can
start initially. Limit the trial to the verified repository ID and two selected
issue IDs at claim and launch. Prove an unrelated issue arriving mid-run cannot
start. Opening the PR for #1 or closing it unmerged keeps #2 waiting. Simulate
a human merge and verify its presence in the base before releasing #2.
The second change runs both protocol suites against the same vectors.
Replay lost responses and restarts
without duplicate model calls or PRs. A private success never unlocks #2.

Exercise two distinct evidence paths.

- **Bootstrap trial.** The worker can verify a first PR without pre-existing
  CI. Report that CI is absent. A workflow introduced by that candidate
  cannot certify its own change. Record the inferred dependency and source
  evidence without requiring the operator to rewrite the issues.
- **Formal release acceptance.** Keep the [existing observer](factory-acceptance.md#freeze-two-actual-source-tasks)
  strict. Prove that missing or changed CI, absent explicit `Depends on:`
  text, missing merge ancestry and fixture evidence cannot qualify a release.
  Use a later eligible pair with a trusted workflow already on the base
  and the required directive, or a separately authorized acceptance project.

## Connection configuration

### MR 16 Reuse GitHub connections

Select a saved GitHub connection for discovery, source reads and publication
across Code Runners and projects. Show the resolved role selections in the
project access review. Keep each publication workflow subject to the project's
explicit confirmation and honor the **Reserved GitHub credential** setting.

**Pass when** a disposable fixture can reuse one saved token for all three roles,
confirm a GitHub write for one project and keep a second project private.
Rotation or revocation fences new use under stale approvals. Private results
remain private and merges require a human. No live GitHub access is needed.

## Follow-ups after the trial

### MR 12 Review larger incoming PRs

Reuse MR 07's coverage accounting in the separate [incoming PR path](../runner_control/review_source.py).
Today it accepts up to eight complete text patches. Verify the base and head
before each batch and before accepting the combined review. Respect existing
privacy, posting limits and exclusions for drafts and Viberr's own PRs.

**Pass when** a nine-file PR gets one coherent report and findings from the
last file are preserved. Missing patches, unsupported binary evidence and
unverifiable content produce an explicit incomplete review. A changed head
invalidates old results. Retries cannot duplicate feedback or multiply limits.

### MR 13 Publish a retained private fix

Keep a bounded, private copy of the exact candidate under the existing
[retention policy](../runner_control/retention.py). The current
[redacted preview](../viberr_runner/private_fix.py) can omit binary changes
and stops at 16 KiB. Offer a complete authorized inspection of the retained
change and **Request PR** only when publication is permitted. Start a new
delivery attempt. The original private run stays immutable.

**Pass when** a project mode change alone performs no write. An explicit
request rechecks repository, base, issue, access, PR capacity, approvals and
publication credential. Revalidate and independently review the exact candidate
before publication. Expired, incomplete, changed or revoked inputs block it.
Never reconstruct a candidate from display text or publish one twice.

### MR 14 Retrieve build outputs

Allow selected build products to be retained separately from source and
downloaded through History. Default retention to off. Show filename, size,
digest, tested commit, verification status and expiry. Use the existing private
storage and cleanup process. Keep signing material, caches and credentials out.

**Pass when** an approved package survives workspace cleanup, downloads with
the recorded digest and expires on schedule. Reject unsafe paths, links,
oversized files, secrets and unauthorized or expired downloads. The ordinary
UI needs no sign-in, so a public or guessable URL cannot grant access. If a
protected download path is unavailable, keep downloads disabled. There is no
automatic release upload or installation.

### MR 15 Assign token budgets by window

Keep reusable, named entries in **Token Budgets**. Each entry is one weekly
reserve, five-hour reserve, weekly drain or five-hour drain. In **Code
Runners**, let a runner select up to one reserve per window and any number
of drains for either window. Group them by window and preview the resulting
limits in time order. Show the active target, next change and reason for
waiting in Activity and Dashboard. Keep Connections focused on accounts.

Each drain sets a time before its own reset and a target percentage remaining.
Use hours and minutes so a five-hour window can have short stages. A stage
starts at its threshold, inclusive. When several apply, use the one closest
to reset, regardless of selection order. Targets replace the normal reserve
for that window only. Never add them together.

| Time until weekly reset | Weekly minimum remaining |
| --- | --- |
| More than 24 hours | 40% usual reserve |
| More than 12 hours through 24 hours | 10% from the 24-hour drain |
| More than zero through 12 hours | 5% from the 12-hour drain |
| After reset, with a fresh reading | 40% usual reserve |

Before each prompt, re-evaluate both windows against the selected account's
fresh readings. Start only above **both** effective limits. At 10% with 13
hours left, wait. At exactly 12 hours, the same balance permits work if the
five-hour limit also passes. A 0% target permits work until exhausted. A
running prompt may finish below a target. Preserve scheduling, pauses, turn
order, drain priority and project limits. Never create work to spend tokens.

Keep balances and refill history per account and window, shared across
runners. A reset ends that window's drain. An unexpected increase during a
drain restores its usual reserve until the original reset, even across a
restart or a later stage. A five-hour refill cannot cancel a weekly drain.
Apply MR 09's provider and freshness rules even when a reserve is omitted.
Keep local models outside subscription checks.

**Proposed guardrails.** An omitted reserve adds no minimum above 0%. Require
a matching reserve for a drain. Reject duplicate start times within a window,
offsets outside that window and targets that increase as reset approaches
or exceed the usual reserve. Validate edits against every affected runner.
Migrate existing combined policies without changing effective limits, shared
usage or refill protection. Where different connections on one runner have
incompatible policies, show the conflict and hold affected work for review.
Never silently select the more permissive policy.

**Pass when** clock-controlled tests prove the example at both boundaries,
an independent five-hour sequence, overlapping drains, equality, exhaustion,
stale readings, early refills and resets. Cover shared accounts, multiple
providers, invalid assignments, upgrades and restarts. Verify the editor and
status displays on desktop and phone. Update the operator guide and README.

## First trial after separate approval

At planning time TokenTock is in **Observe**. The 16 imported issues predate
monitoring. Processing is disabled, the runner is drained and the saved Codex
login is unverified. TokenTock has no approved runner or publication connection.
Recheck the installation before the trial. Run this checklist separately from
the engineering MRs.

1. **Verify the installation.** After an approved deployment, collect the
   [current worker boot evidence](docker-operations.md#qualification-and-readiness).
   Separately authorize live acceptance for the selected account and models.
   Verify the stored login in Connections, source access, Sol for fixes and
   Astra for reviews. Check actual allowance windows, schedule and reserve
   behavior. Keep ordinary processing off during acceptance.
2. **Limit the trial.** Apply the two-issue restriction proven in MR 11.
   Select Automatic checks and approve only the intended Code Runner. Use
   local Ignore for #3–#16 before enabling backfill. Confirm only #1 and #2
   can enter triage. Recheck that no other work can run, including newly
   discovered work.
   A one-PR limit alone does not restrict which issues can start.
3. **Authorize delivery separately.** Approve the GitHub connection selected
   for publication. Allow only opening and maintaining PRs on
   TokenTock, with one open PR at a time. Leave posting reviews and filing
   issues off. Use a disposable copy for any private rehearsal before MR 13.
4. **Observe one dependency.** Only after authorization, release the drain
   and allow the scoped run. Inspect #1's diff, build evidence, review and
   PR description. A human decides whether to merge. Verify #2 waits for that
   merge and then builds on the merged base. A human decides on #2 as well.
5. **Stop and reconcile.** Disable trial processing and restore the drain.
   Record commits, checks, screenshots, model usage, waits and any unresolved
   writes. Follow [recovery](runner-recovery.md) before any retry. Keep the
   remaining backlog on hold until the owner chooses to expand the trial.
