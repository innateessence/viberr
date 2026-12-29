# GitHub work selection

Turn on both **Monitored** and **Fix issues** to discover GitHub issues. Both
switches start off for new projects. Issue execution requires Private or
Contribute, an approved runner, GitHub source access and supported checks.
Turning monitoring off pauses discovery and blocks new claims and launches for
imported issues. Launch checks enforce the pause even for an issue already
claimed. The runner stops active issue work at its next source check.
Manual tasks submitted through the Queue or the queue API can be claimed by an
approved managed runner while monitoring is off. Fixes use private execution
when **Open and maintain Viberr pull requests** is off. A fix can open a PR in
Contribute when that switch is on, required checks pass and the runner has
approved publication access. Humans merge PRs.

On **Projects**, use **Pause** or **Resume** to change monitoring. The **Fix issues**
and **Review PRs** settings stay as configured in the project editor. The row shows the last
successful sync even while paused. Its pending count links to all queued work
for that project, including items waiting for source eligibility. The findings
count opens **Findings** filtered to that project.

The migration from **Autonomous** copies its previous value to both switches
and preserves the saved `enabled_at` timestamp and publication permissions.
`enabled_at` records when both switches were first on and survives pausing and
resuming monitoring.

Discovery imports all issues for visibility. Execution permits new open issues
from the repository owner ID by default. `permitted_author_ids` replaces that
default with explicit GitHub user IDs. Public access and collaborator status
never grant execution permission. Issue bodies and comments remain task data.
Older open issues wait unless `backfill_issues` is explicitly enabled. `viberr:hold` excludes work. Priority labels
`viberr:priority-high` and `viberr:priority-low` map to high and low; otherwise
normal. Native claims consider high, normal, then low priority. Within each
priority, verified PR follow-ups go first. Projects that have never had a native
claim go ahead of those that have. The project with the oldest previous claim
gets the next turn. When turns are tied, local queue creation time and queue ID
decide the order. A claim counts as a turn even if the attempt fails or needs
an explicit retry. Candidate polling, empty claims and replaying an existing
claim leave that order intact across runner restarts and identities.

The UI shows queued totals separately from work eligible under source and
project rules. Native claims require enabled, unpaused execution, an approved
runner and valid project configuration. The queue API still accepts new manual
items and results for existing legacy claims. New claims use the authored
[runner API](runner-run-api.md).

**Open pull request limit** defaults to one per project. It applies to automatic
issue work and manual tasks claimed by the native runner. Queue shows when a
task is waiting for room under that limit, and the runner can claim work from
another project. Viberr counts distinct PRs it opened for the repository,
including publications from another configuration of the same repository and
PRs whose current status is unknown. An unbound project at a previously verified canonical URL counts
the known publications for that URL while it waits for a verified repository ID.

Once those source rules pass, a GitHub issue waits if it already has active work
in Viberr, has an assignee, or is labeled `in progress`, `in-progress`,
`duplicate`, `question`, `design`, `needs design` or `needs-design`. An open PR
that names the issue in its title or body also blocks selection, including drafts.
Viberr recognizes `#123`, `owner/repository#123` and GitHub issue links for the
same repository. **History** records the issue number and reason for each such
skip. Repeated observations of the same issue revision and reason share one
entry. Issue edits, assignment changes and PR closure or edits can remove the
block for queued issues at the next successful sync.

New native issue attempts run qualified read-only intake before creating a task
branch or starting implementation. Intake assesses clarity, scope and signs of
duplicate work. History retains the accepted criteria or the reason intake asks
for information or rejects the work. A changed issue can be queued again after
either intake outcome once current selection checks pass. Other failures use the
explicit retry flow and delivered work retains its result. An older retained
attempt with no saved revision information needs an explicit retry.

Write dependencies and an optional branch on separate issue-body lines:

```text
Depends on: #123, #124
Branch: feat/example
```

Dependencies are limited to the configured repository. Missing, malformed,
cross-repository, cyclic, and unmerged dependencies have visible waiting reasons.
Closing an issue or creating a PR never satisfies a dependency. The branch must
be a valid branch ref, differ from the base branch, and avoid other work-item
branches. Claim freezes branch identity; retry retains it. Fallbacks are
`viberr/issue-N` and `viberr/manual-ID`.

## Two-issue trial scope

In a separately authorized trial, set `VIBERR_TRIAL_SCOPE=99:1001,1002` on the
app service. Use the positive numeric repository ID verified by GitHub followed
by two distinct positive GitHub issue IDs. Use the issue objects' `id` values
and the repository object's `id` value. GitHub displays issue numbers such as
`#1` and `#2` separately. Enter the IDs in decimal without spaces or leading
zeros. Each ID must fit in a signed 64-bit integer. The order of the issue IDs
is immaterial. An unset or empty setting uses ordinary selection. A malformed
nonempty setting blocks new execution across all projects while discovery
continues and triggers Django check `work_queue.W001`.

The scope permits triage and fixes for the two issues, including independent
review within a fix. Selection, claim and launch check the verified repository
and issue identities. Claims pin the whole scope, so changing or clearing it
blocks further launches and grants under the earlier scope. Read-only
reconciliation, cancellation and recovery remain available. Discovery can still
show other work in Queue. All ordinary project, readiness, runner, schedule,
budget and publication requirements apply to the selected issues.

For the bootstrap pair, **Readiness details** records the text that supports an
inferred prerequisite without editing the source issue. Issue #2 waits for a
verified merge of #1 into the configured base. It stays waiting after a private
fix, an open PR, or closure without a merge. Formal release acceptance requires
a literal `Depends on: #1` directive on its own line when #1 is the prerequisite.
[Operator procedure](docker-operations.md#two-issue-trial),
[formal evidence requirements](factory-acceptance.md#freeze-two-actual-source-tasks).

## Approved documentation for issue fixes

In **Projects**, open the project editor and expand **Advanced settings**.
In **Approved documentation URLs**, enter up to six exact public HTTPS pages,
one per line. Use the final URL with its full path. The runner uses anonymous
requests, so choose pages that require no sign-in, credentials, query string or
redirect. Choose uncompressed UTF-8 or ASCII plain text or HTML, up to 256 KiB
per response and 24 KiB of extracted text per page. The runner reads static text
without rendering PDFs or running scripts. The field is empty by default. Saving the list approves those exact
pages for future initial GitHub issue fixes, including private fixes and fixes
that go through the factory. Intake may request up to three entries from that
list. If a requested page cannot be retrieved, the attempt records why it needs
attention before implementation starts.

Clear the field or remove entries and save to revoke approval. Editing the list
invalidates its use by a run that claimed the earlier approval. Issue assessment,
incoming PR review, analysis, manual tasks and PR follow-ups do not use the list.

## Synchronization

New settings default to a 900-second (15-minute) GitHub sync interval. Upgrades
keep the saved interval, including 60 seconds. The field supports 60–86400
seconds. The scheduler waits five seconds between cycles independently of
execution pause. It queues an automatic import only when the configured interval
has elapsed, a GitHub import credential is selected and available, and a monitored
project is ready for issue discovery, PR discovery or a supported base-branch scan.
The first eligible sync can run immediately. An interrupted automatic import can
resume after its project lease expires, subject to provider backoff and any
newer scheduled attempt. Manual jobs, expired import leases and publication
reconciliation still receive attention while discovery is idle.

See the interval on the [Settings page](screenshots/shared-04/settings-desktop.png)
and [Health page](screenshots/shared-14/health-desktop.png), or on mobile in
[Settings](screenshots/shared-04/settings-mobile.png) and
[Health](screenshots/shared-14/health-mobile.png).

Each project has an expiring UUID sync lease, attempt and success timestamps,
conditional page ETags, a retry deadline and a redacted error. Conditional
responses reuse cached provider data and the importer visits every page.
Rate-limit reset and Retry-After headers set a minimum one-minute retry delay.
Failed requests never advance success. **Sync GitHub now** queues an issue or
PR import without waiting for the normal interval. It respects project leases
and provider backoff. Base-branch scans run through scheduled discovery.

Import evaluates competing PRs from the same paginated GitHub issue feed. It
applies competition changes after the full scan succeeds. The selected Settings
credential must still be current before every page and before provider results
are saved. Revocation, rotation or a selection change stops that sync. The next
attempt uses the current selected credential.

Both scheduled and manual synchronization move queued issues to Closed when
GitHub reports them closed. They remain in All work and the Closed filter, but
leave the queued count and filter. Issues first discovered closed use the same
status. Reopening an unexecuted issue queues it again. After an ordinary failure,
reopening still requires an explicit retry. A reopened issue with a changed
revision can be reconsidered after a `needs_info` or `rejected` intake verdict
once it passes current selection checks. Closure never supplies merge evidence.

Repository and author identities are numeric GitHub IDs. Known repositories are
resolved by ID, so renames refresh canonical URLs without duplicating work. Projects are bound to that ID on their first authoritative sync. Once synchronized,
select a different repository by creating a different project. Imported work requires a complete metadata refresh before execution. Backfill is disabled by default.

After a repository transfer, **Allowed Code Runners** in the project editor may
ask you to verify the owner. With monitoring and issue or PR discovery enabled,
use **Sync GitHub now** in **Queue**. For analysis-only projects, wait for
scheduled discovery. After discovery updates the owner and repository URL,
return to **Projects** and confirm which runners may receive source at that URL.

## Incoming pull requests

Enable **Monitored** and **Review PRs** in **Projects** to discover PR review
work. Review PRs starts off for all projects. PR discovery shares the GitHub sync
job, import credential and project lease. Changing **Monitored**, **Fix issues**
or **Review PRs** revokes an in-flight lease. Issue discovery and its enablement
timestamp depend on **Fix issues**.

Discovery checks existing open PRs, including forks, regardless of the issue
backfill cutoff or author policy. Drafts can become eligible when marked ready.
The sync verifies the upstream repository and owner IDs and confirms membership
and revisions on multi-page scans. It rechecks upstream metadata by ID before
using an empty list to retire existing PRs. PRs with deleted head repositories
are ineligible.

After GitHub verifies the repository binding, a failure in the issue or PR feed
holds new claims for that workflow until its next complete authorized scan. The
other workflow can use its own successful results. An incomplete PR scan keeps
the last review set. Shared repository or import authorization failures can
hold both workflows. The retry deadline still applies to the next sync for
either workflow.

Each review item stores the PR number and numeric identities, the branch names
and commit SHAs for both sides, and the draft flag. Multiple changes while
waiting update the same queue item. Verified PRs published by Viberr are
excluded. Drafting or closing a PR removes its pending review from the queue.

The runner's selected GitHub issue-read credential needs **Contents** and
**Pull requests** read access on the upstream repository for both sides of the
private review. Viberr reads the three-dot comparison between the pinned base
and head commits, checks the changed-file and patch line counts, and verifies
UTF-8 source text against the Git blob SHA.
A review accepts up to 32 complete text patches in groups of up to eight files,
ordered by path. The limits are 96 KiB per blob, 128 KiB per patch and 768 KiB
for the combined input. Binary, patchless and incomplete changes produce a
reason in History.

Viberr reviews each group independently and then combines the findings. The
existing 11-second deadline for collecting all GitHub source still applies, so
slow reads can prevent a review even below the file limit.

The qualified reviewer receives the verified input as inert standard input with
tool execution disabled. It uses the selected review model, which defaults to
the project's effective implementation model. Review and implementation share
the project's selected provider account. See [Code runner settings](runner-settings.md).
A private review can run on a project with unsupported checks and read-only
GitHub access. Reviews share the runner's schedule, usage reserves and single
execution slot with coding tasks. A review-only project accepts review work
through approved managed runner claims.

Viberr checks that the PR is still eligible and at the expected revision before
launching each group and before accepting the combined report. A successful
review accounts for every group and returns up to ten findings in total.
**History** shows each attempt, including
findings, clean reviews, failures and cancellations. The complete report is saved
privately against its original commits. The **Post reviews on GitHub** switch
authorizes [eligible feedback from future claims](runner-settings.md#optional-github-review-feedback).
An operator cancellation holds the unchanged revision. A new base or head can
make a failed review eligible again. For an unchanged revision that remains
eligible, open its latest failed attempt in **History** and choose **Retry review**.
The new claim uses the current project settings. GitHub submissions have a single
write attempt.

**Findings** groups actionable feedback from the latest eligible reviewed
revision of each PR. Advancing the PR or closing it removes its old feedback
from the active list. Use the code link to inspect the cited line and **Copy**
to copy the impact, evidence and code citation as plain text. **Dismiss** hides
findings with the same path, impact and evidence on later revisions of that PR.
The original report stays in **History**. Sensitive findings are labeled and
remain private.
Links to deleted lines use the verified comparison base and original file path.
Older reviews that lack those details keep their deleted-line findings in
**History**.

## Issues filed by project analysis

An issue filed through **File verified issues on GitHub** enters the ordinary
GitHub issue feed. Its existence does not queue a coding task. **Monitored**
and **Fix issues** must both be on for automatic issue discovery and claims,
and the project's normal author, hold, backfill, dependency, intake and
competing-work rules still apply. Any resulting PR requires a human merge.
[Optional GitHub issue filing](runner-settings.md#optional-github-issue-filing).

## Supervisor interfaces

`work_queue.services.source_wait_reason(item)` is the shared source policy.
`claimable_items()` supplies ordered candidates; `claim_item()` reloads and checks
policy under project/item locks. Imports and merge-evidence writes share the
project lock. Stale claims cannot win a changed eligibility check. The runner
candidate endpoint returns up to 1,000 eligible projects in native claim order.
The claim uses that ordering within the projects that passed preflight. Native
candidate polling can request `include_reviews=true` to obtain review project
IDs separately. Native claims carry an explicit `review_project_ids` list in
addition to `project_ids` when the reviewer can run. Manual-only coding requests
exclude imported issues and PR follow-ups. Imported issues use native runner
claims with the frozen intake requirement.

`QueueItem.source_metadata` holds current upstream metadata. `source_snapshot`
holds claim-time title/body, repository/issue identity, revision, and metadata.
Title/body and the snapshot remain unchanged while running. Closed/held syncs
request cancellation on active runs. Delivered work retains its outcome.
Explicit retries retain branch/repository/base identity and capture the latest
saved source instructions in a new attempt.

The authenticated source endpoint accepts this request for an initial refresh.

```text
POST /api/v1/runner/runs/<run_id>/source/refresh/
{"claim_token": "<UUID>", "mode": "initial"}
```

The endpoint uses the owned run's selected issue credential. Imports use the
GitHub connection selected in Settings.
New native issue attempts require `mode`. Use `initial` before the first native
intent. The server re-reads the issue and bounded paginated comments, checks
source policy and ownership, and returns `source_snapshot`. The first successful
refresh freezes the comments. Use `continuation` after a native intent is
registered. It rechecks current issue instructions and eligibility and returns
the frozen discussion. Legacy runs and manual work also support requests that
send only `claim_token`.

A new automated attempt also checks live open PRs with that credential before
intake and at source checkpoints through the first delivery intent. The issue
revision uses normalized provider fields shared by list and detail responses,
including the GitHub update timestamp for discussion changes.
An assignment or competing PR first discovered during launch refresh blocks the
claimed attempt. Use an explicit retry once the issue is clear to work on.

Before each new branch push or PR creation, the runner refreshes source with
`"mode": "publication"` and the registered delivery intent's `operation_id`.
The app checks that the intent still owns the checked commit, the claimed
issue and repository identity still match, and no competing PR is open.
It reads all open PR pages to detect reopened publications, including for
native manual tasks. When more than one page is needed, a second complete scan
must agree on open PR numbers and issue references. Issue details are read after
the scan. The limit uses that snapshot together with current run evidence and
the current project limit. A final repository credential grant rechecks current
controls, ownership and saved source state immediately before dispatch. GitHub
can still change after its last response. Read-only recovery can record the
outcome of a previously dispatched publication after eligibility changes.

After the run releases the execution slot, the existing scheduler checks
recorded publications for closure, reopening and human merges. A verified
unmerged closure makes room for another publication. If a failed or cancelled
run already recorded the PR, the scheduler still tracks that PR against the
limit and preserves the run's outcome. A verified human merge releases
dependencies for a successful linked issue fix. It can also release dependencies
when GitHub closed the issue after the owned PR creation began and that closure
triggered cancellation. The provider merge time must be at or before the
cancellation, with a five-second allowance for clock skew.

Post-delivery checks can follow a repository rename under the same verified
owner. After a project is deleted, a replacement needs a verified binding to
the same repository and owner and a current read credential before it can
observe the previous project's PRs. If the replacement has no verified
repository ID, enable **Monitored** and **Fix issues** and run an authorized issue
sync to establish that binding. An owner transfer or unavailable read grant
keeps unresolved PRs counted. An attempt with only an unconfirmed branch push
needs the existing publication reconciliation before retry.

With **Monitored** and **Fix issues** on, the same checks also watch open,
non-draft PRs that Viberr delivered. A current GitHub Actions failure or a
trusted maintainer's formal request for changes can queue one new native attempt
for that event, subject to the original and current repair limits. This applies
to PRs from manual submissions too. Follow-ups use the original task and the
last verified commit. Issue-linked follow-ups still require the original issue
to be eligible and unchanged. A follow-up can proceed when its original PR
fills the project limit. Other Viberr PRs still count toward the limit, and
competing PRs can block work on the same issue.

If the PR closes, becomes a draft, changes head or base, or the feedback is
withdrawn or superseded, the pending repair stops. A repair that passes the
required checks can fast-forward the existing branch on the same repository or
fork. The PR link stays attached to the queue item even if the repair fails.
Every attempted event keeps its own run in History. Human review and merge
remain required.

A 503 means fresh context is unavailable and launch must wait. A 400 reports a
source or eligibility change. A 409 reports an ownership conflict or cancellation.
Changes between claim and initial launch require an explicit retry. The
supervisor must refresh source before launching an agent and honor cancellation
at later checkpoints.
The Python service is `refresh_issue_for_launch()`.
Call it with keyword arguments and supply `runner` and `run_id` for owned runs.
Launch requires a successful fresh read. Base SHA, model, validation profile,
and effective policy belong in the immutable run context alongside the source
snapshot.

Only trusted provider reconciliation may call the keyword-only service:

```python
record_verified_merge(
    repository_id=repository_id,
    issue_number=issue_number,
    pull_number=pull_number,
    merge_sha=observed_merge_sha,
    merged_at=observed_merge_time,
    provenance="github-pr-read",  # or controlled bootstrap reconciliation
    operation_id=stable_operation_id,
)
```

It stores durable `MergeEvidence`, validates IDs/commit format, and rejects
conflicting evidence. Exact replay is idempotent. The caller must verify the real
GitHub repository, PR, and observed merge first; the service deliberately has no
public arbitrary-JSON evidence endpoint. Explicit bootstrap may seed already merged prerequisites from verified provider
observations. Human-merge reconciliation records actual verified merges through
this interface, including when issue closure/reporting
is still pending. Dependency lookup uses repository ID and issue number.


The configured `Project.base_branch` stays blank when the operator chooses the
repository default. Synchronization updates `github_default_branch` separately;
new claims freeze the current effective branch, while retries retain their
original checkout branch. Source-policy revisions include the discovered default.

Lock ordering is controller and runner identity (for owned transitions),
settings/credentials (when needed), projects by ID, queue items by ID, then run
updates. Source refresh fetches without locks, then rechecks its original runner,
controller proof, run, credential selection, and claim before applying anything.
Import takes the settings lock before applying a provider response and releases
it before requesting the next provider page.
Requeue takes project/item locks before updating runs to avoid an inversion with
source cancellation. Real PostgreSQL tests overlap imports with runner claims
and provider refresh with requeue under bounded statement timeouts.


Each `Run.source_snapshot` retains its own claim-time source immediately, even if
context collection never succeeds. The first successful, claim-fenced comments
refresh finalizes that run's snapshot once; retries update the queue item's next
attempt without rewriting previous run history. Run API readback and history titles
use this durable snapshot. A provider response must match both the frozen source
and the accepted current database revision; delayed older responses cannot undo
newer synchronization or authorize stale work.

The generated `viberr/manual-` branch namespace is reserved for manual tasks.
Collision checks include both explicit and inferred branches for every source;
a conflicting imported directive cannot take a manual fallback or starve the
remaining queue. Oversized dependency numerals become visible selection errors,
and malformed foreign issue data cannot abort later project imports.


Fresh repository metadata participates in launch authorization. A partial read
that detects an owner transfer clears runner approvals and leaves the owner
unverified until complete repository metadata arrives. The default author
policy then uses the verified owner ID. Explicitly configured author IDs keep
their intended meaning. Both the configured base and
the current remote default are protected task branch names, including when those
branches differ. Frozen checkout settings are retained; a new default that equals
the task branch blocks launch.

Only a successfully claimed, frozen branch reserves its name. Unclaimed issue
directives, including foreign or held issues, cannot reserve other work's names.
Competing admitted issues for the same branch are resolved by the normal atomic
claim order; the losing candidate then waits for the branch collision.

Normal project edits lock the current project after settings and retain all
server-owned GitHub identity, default-branch, enablement, and synchronization fields.
A stale name/form save cannot erase a synchronization result or permit repointing
a bound repository. Synchronization also fences a changed configured repository
before binding the response to work.


Repository observations use the server-owned `github_authority_version` together
with the complete accepted repository ID, owner ID, default branch, and canonical
URL. Both polling and launch refresh capture that state before network collection
and compare it under the project lock before applying any source changes. Every
accepted observation advances the version, including identical metadata, so a
newer accepted observation fences earlier in-flight replies. Import issue pages
and the final synchronization cursor are also bound to the accepted authority
state. A conflict waits for a fresh collection; it cannot restore an old owner,
unprotect a new default, overwrite a rename, cancel work, or finalize comments.
Normal project edits preserve this version with the other server-owned metadata.
Projects start at authority version zero; accepted provider observations advance it without changing author/backfill settings.

## Fork publication

Set **Fork URL** to publish through an existing GitHub fork. The configured
repository remains the upstream for issue discovery, checkout, base selection,
open PR limits, and merge evidence. The publication credential needs upstream
read access and fork push access. Viberr pushes the task branch to the fork
and opens the PR in the upstream repository for human review and merge. A blank
fork URL uses the configured repository for the task branch as well.

A claim freezes the fork selection. The assigned runner verifies the fork's
direct upstream parent and saves its numeric repository and owner IDs when it
registers the inspected context. Later claims inherit those IDs. Changing or
removing the URL clears the pins and stops further execution and publication
under earlier claims, even if the old URL is restored. A fork transfer or a
provider identity mismatch blocks writes. Retry with the intended configuration
once the earlier run has reconciled any owned publication.

If publication may already have started, recovery uses the original inspected
fork and upstream PR identity with read-only access. After reporting completes,
the scheduler verifies the upstream PR's exact fork, head branch and tested
commit before recognizing closure or a human merge. Those reads continue to
use the original route after a fork setting change. A PR whose original route
can no longer be verified remains counted against the upstream limit.

Fork URL checks cover stored GitHub tokens and their retained versions,
including unselected tokens. Names already in Git history, PRs, or immutable
run records remain visible there, so rotate any credential exposed in a name.
