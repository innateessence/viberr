# Code runner configuration

Open **Configuration → Code Runners** to add or manage named profiles. Each
profile selects a reusable schedule, processing controls, a connection and model
for each workflow, and retention. The Docker runner uses these profiles to work through one
shared queue, one task at a time. Issue discovery uses its own connection and
interval in **Settings** and follows its own schedule.
The shared runner checks the queue at the shortest polling interval among
enabled, unpaused profiles. The default profile polling interval is 60 seconds.

## Priority and tasks per turn

Code Runners lists profiles in priority order. Drag the handle or use the
up and down arrow buttons to move a profile. Each move saves immediately.
Reordering starts the next selection at the new top and leaves active work on
its selected profile. See the list on [desktop](screenshots/shared-10/priority-desktop.png)
and [mobile](screenshots/shared-10/priority-mobile.png).

**Tasks per turn** is blank and displays **Disabled** by default. Leave it
blank for unlimited work while eligible, or enter a positive whole number
to give other eligible profiles a turn after that many new claims. The
**Enabled** switch controls whether the profile can work. With every turn
blank, the first eligible profile wins each task and the others act as backups.
An unlimited profile can keep its turn while eligible. Give every participating
profile a number if you want it to yield regularly. With two eligible profiles
set to 2 and 1, the cycle is A, A, B, then starts again.

Each task still needs an approved profile, an open schedule, required connections
and enough allowance. Selection skips unavailable profiles. A profile can keep
working if it is the only eligible choice. Turns survive restarts and count
new claims, including failed tasks. Prompts, retries of the same claim and
recovery of active work consume no extra turns.

On upgrade, processing is disabled and the old **Task cap per window** is
retired. Every profile starts with turns disabled. A profile formerly limited
to one task per window can now work throughout an open schedule. Review the
schedule, priority and turns before enabling each profile. See the turn field
on [desktop](screenshots/shared-14/runner-processing-desktop.png) and
[mobile](screenshots/shared-14/runner-processing-mobile.png).

## Models and schedules

In **Task models**, choose a connection and model for **Fix issues**, **Review PRs**
and **Analyze project**. Select **Disabled** to skip a workflow on that runner.
Review and analysis can choose **Same as fixes** to use the project’s effective fix
connection and model. To use a different model on the inherited connection, choose
it in that row. The model override follows the fixes provider and applies when the
project uses a compatible provider. A row that inherits from fixes requires fixes to
be enabled on the profile.

For example, choose an Ollama connection for fixes, a Codex subscription for PR
reviews and **Same as fixes** for analysis. For all-Codex work, select the same
subscription for each row. If available on your account, use `gpt-6.2-sol` for
fixes and `gpt-6.3-astra` for review and analysis.
The suggested models depend on the selected connection. Select **Enter a custom
model ID** to use another installed or accessible model. Explore the editor on
[desktop](screenshots/shared-14/task-models-desktop.png) and
[mobile](screenshots/shared-14/task-models-mobile.png).

Each workflow uses the profile’s schedule. A subscription’s connection supplies
its token budget. In **Projects**, review the provider, connection and model for
each workflow before confirming source access. Changing the recipient can require
new approval. An unverified login appears with a warning and cannot receive source.
Open **History** to see the connection and model pinned to an attempt.

In **Projects**, with **Fix issues** enabled, keep **Require independent review**
on to require a separate review of each fix before it can finish or publish.
New projects start with independent review on. Existing projects keep their
previous requirements until you enable it.
Any mandatory [factory roles](factory-routing.md) still apply when the project
switch is off. The project’s **Review PRs** switch controls incoming pull request
discovery and can stay off.

Independent review uses the full factory workflow. It adds intake and
specification on the fix connection, then reviews and a decision on the review
connection. These stages use model time and, for subscriptions, count against the
selected accounts’ allowances. Additional required reviews and repairs can use
more of both.

The Code Runner’s **Review PRs** row supplies the connection and default model
for fix reviewers and decisions. Compatible role model overrides take
precedence. For example, Ollama can build the fix and a Codex subscription can
review it in a separate read-only session. Fixes that need review wait if the
review row is disabled or its connection is unavailable. In the project access
confirmation, check the account and models that will receive the fix.
See the confirmation on [desktop](screenshots/shared-12/fix-review-access-desktop.png)
and [mobile](screenshots/shared-12/fix-review-access-mobile.png).

The runner checks model access only for eligible work, and the check can use tokens.
A valid result is shared across task types that use the same model and account on
the same worker and runtime profile.

Open **Configuration → Schedules**, directly below Code Runners, to create,
edit, and delete named schedules. A schedule owns its processing mode, timezone,
and time ranges. Choose it in the code runner's Schedule field. Multiple
runners may use the same schedule. Editing it updates every assigned runner at
its next processing gate.
An assigned schedule cannot be deleted until its runners use another schedule.
The default **Always on** schedule remains available for new runners.

## Token Budgets

Open **Configuration → Token Budgets**, below Schedules, to create reusable named
budgets. Open a subscription under **Connections → Manage** to choose its policy.
Each budget sets weekly and five-hour usage reserves, defaulting to 40% and 0%
respectively. For subscriptions with both windows, new work under the defaults
requires more than 40% weekly and more than 0% five-hour remaining. Equality
blocks work. Profiles that use
the same subscription share its readings and reset history. Separate subscriptions
using the same policy each keep their own allowance. Editing a budget applies to
every assigned connection at its next gate. The
runner checks current processing controls and live usage before starting each
prompt, including an authentication probe, issue intake, private pull request
review or pull request repair.
It checks again after preparing source and reading any pull request feedback.
An active prompt may finish while usage is blocked, subject to cancellation,
runner controls and its existing deadlines. A prepared operation on a claimed
task keeps its identity and can start when fresh readings pass the required
thresholds within its deadline. If an authentication diagnostic loses permission before its
first start and the worker proves it never started, the runner retires it so a
different eligible task can proceed.

**Weekly drain** sits below the reserves in the editor. **Drain tokens at**
sets how many hours before each account’s provider-reported
weekly reset the lower **Drain target (%)** takes effect. New budgets in the
editor start at 24 hours and 5% remaining. Use 1–167 hours to drain or 0 hours
to turn draining off. The budget list shows each policy’s timing and target. The target can
be as low as 0% and must be at or below the usual weekly reserve while draining
is enabled. New prompts wait when usage remaining reaches the target. A prompt
already running may finish below the target. For subscriptions with a 5-hour
window, its reserve applies throughout, including across a 5-hour reset. Fresh readings after the weekly reset restore
the usual weekly reserve. If the weekly allowance increases during an observed
drain, the runner restores the usual weekly reserve for that account until the
reset time first observed during that drain passes. An active prompt can finish, and
new tasks and prompts follow the usual limits during that time.

When a profile can use expiring allowance for the task at hand, it takes
priority over profiles using regular allowance. Eligible draining profiles
follow their own turn order. The ordinary turn resumes when drain no longer
applies. Pauses, schedules, project limits and publication rules still apply.
**Activity** and **Dashboard** show remaining allowances and drain state from saved
per-connection reports. During an open processing window with no eligible work or
pending authentication, the runner refreshes one authorized subscription per
poll. Idle polling checks each account at most once every 150 seconds and can
detect a refill without starting a model. The pages show stale readings when a
connection has missed its freshness window.

The trusted runner reads the selected Codex or Claude subscription's live usage
endpoint through its private controller API. The runner journals the private
subscription binding and uses local connection references in reports. Budgeted
work requires fresh readings for both windows. Codex can use just the weekly
window when the provider explicitly confirms weekly-only coverage for the
selected subscription and its 5-hour reserve is 0%. The usual weekly reserve,
drain target and reset rules still apply. The current Codex integration has no
affirmative coverage signal, so a missing 5-hour reading still blocks budgeted
work. Check **Health → Schedule and processing diagnostics** for missing window
confirmation or a conflicting 5-hour reserve. Missing, invalid, expired,
unsupported or failed required readings block new prompts on the affected account.
An Ollama-only task uses no subscription budget. Every participating subscription
with a budget must meet its own thresholds.
Provider login expiry requires renewing the selected login. Budget changes do not
enable processing or bypass runtime/account qualification.

The upgrade carries a runner’s saved policy to its subscription when the assignment
is unambiguous. When old runners assigned different policies to the same subscription,
open its connection and save a budget selection to resume processing.
Keep the app and runner images on matching releases. The shared runner payload
uses schema version 5, profile configuration uses version 2 and claim snapshots
use version 1. [Configuration API](runner-run-api.md#selection-and-claim).
See the [budget list](screenshots/shared-07/token-budgets-desktop.png) and
[mobile editor](screenshots/shared-07/token-budget-edit-mobile.png).

## Execution settings

New profiles start disabled and can be saved before the Docker runner is
enrolled. Enabling work requires the existing shared runner and the verified
isolated runtime described in [Docker operations](docker-operations.md).
Open **Health** to inspect the machine enrollment and processing diagnostics.

New runners use the default isolated execution policy, empty runner-level setup
and validation command lists, and time limits of two hours per task, one hour
for implementation, and 30 minutes for validation. The worker still runs its
required validation checks. Editing a runner preserves its stored policy, command
lists, and time limits. Projects can still override policy and command lists.

To delete a profile, finish or reconcile its active work, then open its editor
and choose **Delete code runner**. Run history stays available. The built-in
default profile can be edited, disabled or moved in the priority order.

Choose **Scheduled time ranges**, then select the start days and enter a **Start time**
and **End time**. Use **Every day**, **Weekdays**, or **Weekends** to select days
in one step. Choose **Add time range** for another set of days or hours. When the
end time is earlier than the start time, the range continues into the next day.
For example, selecting Friday with 22:00 to 06:00 runs from Friday evening into
Saturday morning. Times follow the selected IANA timezone, including daylight
saving changes. Use **Continuous** to run at any time and keep saved time ranges
for reuse. See the editor on [desktop](screenshots/shared-14/schedule-ranges-desktop.png)
or [mobile](screenshots/shared-14/schedule-ranges-mobile.png).

Project fields can inherit runner settings, use a project value, or clear a value.
A blank input with inheritance selected inherits from whichever runner claims the
task. Clearing a required value produces structural errors. Overrides cannot
change runner pause, schedules, or connection budget policies. The project editor previews
the default runner; each runner's editor shows its own effective project
configuration. Setup/validation commands are lists of strings, executed only
inside the configured isolated task policy.

Choose **Checks** in the project editor. **Automatic** discovers build and test
requirements during intake for fixes, including manually queued fixes. The worker
prepares tools and dependencies from approved package sources and runs the required
checks offline against the candidate. Open the attempt in **History** to see the
detected tools, check commands and results, and any setup or verification blocker.
Private project analysis requires **Python 3.12 unittest**. **Viberr** runs its installed eight-check
recipe. **Python 3.12 unittest** discovers tests in `tests/` for standard-library
projects, including projects with source in `src/`. The worker runs those checks
without third-party packages. Missing or failing tests block pull request delivery.
New projects start with **No supported checks**, which allows issue monitoring and
sync while native work waits for a recipe. The queue API accepts manual submissions.
New claims require an approved managed runner and current project access.
Existing projects can keep **Use runner settings** to inherit their assigned
runner's validation policy. The editor previews the default runner. Selecting
an explicit option applies it to every runner for that project.
Changing the recipe invalidates preflight for future claims and prevents further
execution or publication under an incompatible active policy.

**Review PRs** can run on monitored repositories with **No supported checks**.
Private reviews use the connection and model resolved for PR reviews,
and the GitHub read credential. The app fetches the pinned pull request
revision and gives the qualified read-only reviewer a bounded file containing the
diff and relevant source. The worker disables the reviewer's tools. Reviews
require no repository publication credential.
They share the runner's schedule, reserves, turns and claim slot with coding
work. The runner verifies the current revision before the prompt and before it
saves a private report in History.

## Issue assessment

In **Private** and **Contribute**, eligible GitHub issues receive a read-only
assessment before fix intake. The runner uses the approved fixes account and
intake model, GitHub read access, and the same processing slot, schedule,
preflight and token budget. Assessment uses model allowance and leaves fix turns
available for implementation. **Observe** continues to discover issues without
model calls.

The worker receives a bounded copy of the issue body, recent comments, and
related issue numbers and titles. It recommends readiness, clarification or
skipping. Tools are disabled and the assessment stays private. Viberr checks
quoted prerequisites against the supplied text. Local `#123` references in clear
prerequisite statements or under a **Prerequisites** heading can qualify. Related
titles, links and suggested order supply context. If the issue body or an included
comment is clipped, a proposed Ready result needs clarification.

Viberr keeps explicit `Depends on: #123` directives binding and verifies merges
for all prerequisites. A valid current assessment and satisfied prerequisites
allow ordinary fix intake to check scope and acceptance against the source.
Failed or malformed assessments block implementation. Edits make a prior
assessment stale until an operator resets the issue in Queue. A later merge can
release an unchanged issue without another assessment.
[Queue readiness and operator actions](docker-operations.md#queue-readiness).

The app migration leaves queued GitHub issues awaiting assessment and preserves
active runs and completed work. Keep processing disabled until the current worker
boot and the selected provider, account and model pass acceptance.
[Upgrade procedure](docker-operations.md#drain-backup-and-upgrade).

## Optional GitHub review feedback

Turn on **Post reviews on GitHub** in **Projects** for a monitored project with
**Review PRs** enabled. The switch defaults off and applies to future claims.
Turning off **Review PRs** clears the switch. Pausing monitoring suspends posting.
Enabling the switch leaves existing attempts unchanged. **Retry review** queues
a new attempt after a failed review. That attempt uses the opt-in in effect at
the new claim.

Select a **Repository credential** in **Code Runners** or its project override.
The GitHub account needs push access and the token needs pull request write
permission on the upstream repository, including when a fork supplies the PR
branch. Missing, changed, revoked or insufficient credentials hold GitHub
feedback while the private review can still proceed with its own credentials.

Viberr can post one comment review of up to three suggestions per PR head. Each
suggestion uses fixed wording for its check and a verified file path and line.
Suggestions on deleted lines identify the original side of the change. The
model’s impact, evidence and other prose stay in the private report. Every
finding must match a supported check for the report to qualify. The checks cover
empty input, missing values, zero divisors, off-by-one errors, compatibility,
lost updates, error paths and resource leaks. Clean reports and reports with any
sensitive, potentially private or uncategorized finding stay private.

Viberr skips dismissed findings and repeats of the same check at the same
location within a review. Across revisions of a PR, it also skips feedback
already attempted for the same original path, check and normalized impact.
It skips the publication account’s own PRs, stale revisions and reviews
completed while posting is paused or outside the processing schedule. The rolling
cap is three submissions per upstream repository in 24 hours across projects,
including attempts with uncertain delivery. Feedback is visible to people who
can access the GitHub PR. Only a human approves or merges.

The runner checks the first page of up to 100 prior GitHub reviews. A full page
holds posting because the lookup cannot verify the review history. Immediately
before posting, the runner refreshes its configuration, then reads and verifies
the current GitHub PR. The app locks the records and rechecks authorization,
limits and dismissals against the reserved comment.
The checks and GitHub submission are separate operations. GitHub receives the
pinned head commit, and a late PR or settings change can still race the write.

Open the review in **History** to see its GitHub posting outcome. There is one
GitHub write attempt. After an ambiguous GitHub response, the runner can look
for the original review on that same bounded page. The runner can retry an
interrupted exchange with the app once. If only result reporting failed, it
resends the exact result it already has and skips the GitHub lookup. Otherwise
it restarts feedback preparation and uses a read-only GitHub lookup for any
reserved submission. If delivery remains uncertain, check the upstream PR.

## Private project analysis

Turn on **Monitored** and **Analyze project** in **Projects** and select
**Python 3.12 unittest** under **Checks**. Scheduled sync uses the configured
base branch or the confirmed default branch. It queues at most one scan claim per
project per UTC day. Scans use the resolved analysis model and share the provider
account, release qualification, schedule, reserve and single active slot with
the runner's other tasks.
The app uses GitHub read access to fetch the pinned source. An explicit GitHub
rate limit stops the current scan. Other transient source-read failures can be
retried within the read deadline. The full report is saved privately in Viberr.

A scan rotates through a sample of up to eight Python application files, each
up to 64 KiB and up to 384 KiB total. Tests and common vendor and dependency
paths are outside that sample. The source reader requires a complete GitHub
tree within 20,000 entries and a 4 MiB response. The reviewer can report one
candidate. A clean scan records the result for its sample in History.

**Reproduced crash** means the isolated, installed check read a supported
calculation from the pinned source, passed on its control input and observed
the reported error twice at that calculation. It supports division-by-zero
and index errors in a module containing only simple, unannotated top-level
formula functions, with optional module and function docstrings. Each function
has a single return expression. Supported formulas calculate a mean, divide two
numeric values or return the first or last element of a numeric list. Imports,
decorators and other statements fall outside the supported subset. The check
reads the expression as data and evaluates it with its own fixed operations.
The result establishes the fault in that calculation. End-to-end behavior still
requires a separate application check. Unsupported cases and failed reproductions
remain **Unverified crash**. If a usage reserve blocks starting the optional check,
the scan saves the private crash report as unverified. Performance claims remain
**Unmeasured optimization**. Sensitive reports withhold details and skip the check.

**History** keeps each attempt pinned to its recorded branch and commit.
**Findings** considers up to ten reports with findings for the last reconciled
base-branch commit per project, with reproduced crashes first. A clean scan of
another sample leaves earlier findings for that commit visible. Dismiss hides the same
finding on later scans, including after a commit change. Use the source link
to inspect the exact cited line.

## Optional GitHub issue filing

In **Projects**, turn on **File verified issues on GitHub** under **Analyze
project**. Filing defaults off. The switch authorizes only new analysis claims.
Turning off **Analyze project** clears the switch. Pausing monitoring or
processing stops new filings. The trusted runner can file only after the app
has saved a successful private scan and verified its authority again. Filing
uses a 15-minute window after scan completion and ends when the runner
acknowledges reporting.

Select a **Repository credential** in **Code Runners** or its project override.
The GitHub publication account needs push access on the upstream repository,
and the token needs permission to create issues there. The upstream repository
must be unarchived with issues enabled. A fork credential alone is insufficient.
Use a separate credential and token from every issue import or issue-read
selection across projects and runner defaults. Matching token material in
separate credential records also blocks filing.

Only supported, reproduced crashes qualify. The issue uses fixed wording
for the verified calculation failure, control and reproduction evidence,
and expected behavior at a pinned source location. Unverified crashes,
performance observations and sensitive findings stay private. Dismissed findings
are ineligible. Before submitting, the runner
rechecks the pinned upstream repository, owner and base-branch commit, and
looks for a match in open and closed issues and open pull requests, including
drafts. The runner reads up to six pages of 50 entries from the upstream issue
listing. If the list continues beyond the cap or the runner cannot verify
that it has the complete list, it holds filing. Exact markers and matching
locations and failure descriptions help identify duplicates. Text-based
matching can occasionally hold work with a different cause or miss a
differently worded report. The last eligibility check and the GitHub write
are separate operations. A late change to the branch, repository settings
or permissions can race the issue submission.

There is at most one attempt per upstream repository in a rolling 24 hours
across projects, including rejected attempts and those with uncertain delivery.
After an attempt is dispatched, Viberr skips that finding on later scans even
if its wording, line or commit changes or the GitHub issue is edited or closed.
After an interrupted or ambiguous submission, a read-only lookup requires the
original actor and an exact match for the marker, title and body. Viberr never
submits again for that finding. If two transient attempts to record the
result fail, the runner keeps the completed claim and checks again until
reporting succeeds or the 15-minute window closes. **History** shows the filing
outcome and links to a confirmed issue. If delivery remains unconfirmed, check
the upstream issues on GitHub. Current analysis findings also show the filing
outcome for their scan.

A filed issue can lead to a fix through ordinary GitHub issue discovery only
when **Fix issues** is enabled and the issue meets the project's selection
rules. Analysis never queues a coding task directly. Only a human merges PRs.
[GitHub work selection](github-work-selection.md).

## Repository and runner settings

`GET /api/v1/projects/` exposes the saved selection as `validation_profile`.
`null` indicates legacy inheritance. The runner configuration reports the effective
selection for the authenticated runner and binds it to the claimed policy digest.
The project fields `require_independent_review`, `review_prs`, `publish_reviews`,
`analyze_project` and `file_issues` report the saved switches.

In **Projects**, enter the original repository in **Upstream GitHub repository URL**
and optionally enter an existing GitHub fork in **Fork URL**. Both use HTTPS URLs.
With a fork configured, Viberr reads and tests against upstream, pushes its task
branch to the fork, and opens the pull request upstream for human review. The
selected runner publication credential needs upstream read and pull request access
and permission to push to the fork. Issue imports use their existing credential.
Leave **Fork URL** blank to use the upstream repository for task branches as well.

Viberr verifies that the configured repository is a fork of upstream and records
the fork's GitHub repository and owner IDs before work starts. Changes to **Fork URL**
apply to future work and prevent further execution and publication under the previous
selection. `GET /api/v1/projects/` includes the normalized `fork_url` for a valid
selection and returns `null` when the URL is blank or withheld.
If Viberr cannot read its stored GitHub credentials, it withholds fork URLs.
Restore the original `VIBERR_CREDENTIAL_KEY` if it is missing before setting or
editing a fork URL.

`GET /api/v1/runner/configuration/` requires a runner identity bearer token.
The response includes a shared configuration revision and the enrolled machine’s
profiles in priority order. Each profile carries its own revision, settings,
approved project definitions and selected credential metadata. The shared
account inventory covers the subscriptions used by those profiles. The response
withholds credential secrets.

Claim preflight supplies the shared revision and the selected profile ID. Inside
the claim transaction the app checks the configuration again and pins the selected
profile, effective settings and credential references. Active runs keep their
selected profile, with later gates checking its current pause, schedule and reserve
controls. Backend, model, instruction and command edits apply to new attempts.
Authority checks can stop active work if the effective provider or model changes.
Credential delivery validates the selected profile’s references and grants.
