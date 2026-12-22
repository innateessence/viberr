# Vibearr implementation progress

This is the record of the original 16-MR roadmap. Its UI previews and qualification
reports are historical evidence. See [current status](plan-status.md) for the
shared runner rollout and release requirements.

See the [MR roadmap](project-monitoring-plan.md) for scope and acceptance
criteria. Each branch builds on the previous reviewed branch. Done means
the engineering checks and both reviews passed. Humans merge the branches.
Live acceptance and deployment remain separate.

| MR | Scope | Needs | Status | Branch and commit |
| --- | --- | --- | --- | --- |
| 01 | Simplify Coding Runners | — | Done | `feature/mr-01-runner-settings` · `aa077e8` |
| 02 | Separate monitoring from issue fixes | — | Done | `feature/mr-02-monitoring` · `a4591fb` |
| 03 | Make Projects the home screen | 02 | Done | `feature/mr-03-projects` · `8f48156` |
| 04 | Select actionable issues | 02 | Done | `feature/mr-04-issue-selection` · `3892648` |
| 05 | Track and limit outgoing PRs | 04 | Done | `feature/mr-05-delivery-limits` · `a62e906` |
| 06 | Validate a second codebase | — | Done | `feature/mr-06-validation` · `02a5345` |
| 07 | Publish via a fork | 05, 06 | Done | `feature/mr-07-fork-delivery` · `92e6da3` |
| 08 | Repair our own PRs | 07 | Done | `feature/mr-08-pr-followup` · `78a1fda` |
| 09 | Share available capacity | 08 | Done | `feature/mr-09-scheduling` · `484eff1` |
| 10 | Discover incoming PRs | 02 | Done | `feature/mr-10-pr-discovery` · `1dcb5f9` |
| 11 | Run private reviews | 10 | Done | `feature/mr-11-private-reviews` · `e266a06` |
| 12 | Show actionable findings | 03, 11 | Done | `feature/mr-12-findings` · `bf1e2e9` |
| 13 | Publish authorized reviews | 05, 12 | Done | `feature/mr-13-pr-feedback` · `23f206d` |
| 14 | Analyze the base branch | 06, 09, 12 | Done | `feature/mr-14-analysis` · `cfdc916` |
| 15 | File verified issues | 05, 14 | Done | `feature/mr-15-issue-filing` · `7a24c82` |
| 16 | Integrate Projects across workflows | 08, 09, 13, 15 | Done | `feature/mr-16-overview` |

### MR 01 · Simplify the coding runner editor

Remove the execution section and its six inputs. Use model defaults on create
and preserve protected values on edit, including concurrent updates. No schema
change. Project overrides still apply.

Docker unit and packaging checks passed. After remediation, 148 focused tests,
migration drift, Django checks, Black, Ruff and mypy passed. Chromium verified
create and edit on [mobile](screenshots/runner-settings/runner-add-mobile.png)
and [desktop](screenshots/runner-settings/runner-edit-desktop.png).

Sol approved after the settings lock and invalid policy fallback fixes.
Astra approved the complete change and browser evidence.

### MR 02 · Separate project monitoring from issue fixes

Apply `projects.0002_project_monitoring` to copy Autonomous into both settings.
Keep first enablement, manual work and existing publication rights unchanged.
Both controls default off. Pausing blocks new claims and the next source check.
Use Projects for edits. Django admin displays these two settings read-only.

Docker passed 1,030 application tests, including migrations and concurrent
claims. The final copy passed 204 focused tests, Black, Ruff, mypy, migration
drift, Django and two-tab Chromium checks on
[mobile](screenshots/monitoring/project-create-mobile.png) and
[desktop](screenshots/monitoring/project-list-desktop.png).

Sol approved after stale-edit, pagination, partial-save and copy fixes.
Astra approved the final diff and browser evidence. A sync page taking over
ten minutes can expire its lease and be replayed on the next poll.

### MR 03 · Make Projects the home screen

Serve Projects at `/` and Queue at `/queue/`. Keep filtered bookmarks, CLI
and API access. Show last sync, pending work, conditional publication and
version-checked pause or resume. No schema change.

Docker passed worker qualification, restart, backup, restore and browser
smoke checks. The application suite ran 685 tests with 13 skips. After final
changes 183 targeted tests passed, as did style, types, migration and Django
checks. Chromium passed six navigation tests, deletion and project workflows on
[desktop](screenshots/projects/projects-home-desktop.png) and
[mobile](screenshots/projects/projects-home-mobile.png).

Sol approved the revised navigation, bookmark and error handling. Astra
approved the complete diff and captures. Publication still requires passing
checks and a runner with GitHub access.

### MR 04 · Check issue suitability before creating a task branch

Apply work_queue.0002_issue_selection for competing PRs and deduplicated
skip reasons. Preserve source rules and reconsider revised intake decisions.
Require qualified read-only intake before the first build. Generic HTTP claims
serve manual tasks. Run qualify-roles on every new qualified worker boot.

Docker passed 1,110 application tests, migrations, Django, Black, Ruff and
mypy. Portable suites ran 1,030 runner and 379 executor tests with 23 skips.
All 222 final focused runner tests passed. The disposable worker passed
restart, read-only intake and credential isolation checks. Chromium verified
[History](screenshots/issue-selection/history-desktop.png) and
[mobile decisions](screenshots/issue-selection/intake-mobile.png).

Both Sol reviews and Astra's final review passed after corrections for
late competition, model selection, receipt validation, retention and retries.
Matching uses explicit references and bounded reads. Older purged issues
without a saved revision and late conflicts after claim need explicit retry.

### MR 05 · Limit outgoing pull requests and reconcile verified deliveries

Apply projects.0003_project_max_open_prs for a default limit of one.
Count outstanding Vibearr PRs across configurations of the same repository.
Recheck permissions, work, source, capacity and the tested commit before
writing. Use trusted commit messages and a journaled PR identity. Only
verified human merges can satisfy issue dependencies.

Docker passed 1,143 application tests, Django checks, migration drift,
Black, Ruff and mypy. The 1,047 runner and 379 executor tests had 23 skips.
Chromium passed six navigation tests and both deletion workflows. Confirmed
[Projects](screenshots/delivery-limits/projects-desktop.png),
[capacity](screenshots/delivery-limits/queue-desktop.png) and
[mobile editing](screenshots/delivery-limits/edit-mobile.png), including
a stale tab and a limit change.

Sol approved the controller and runner after fixes to pagination, grant
changes, repository replacement, lost acknowledgements and cancellation.
Astra approved the final diff and browser evidence. GitHub accepts a branch
name at PR creation. A concurrent ref change or lost access during recovery
can require operator reconciliation. No live publication was attempted.

### MR 06 · Run installed Python unittest checks for other projects

Apply projects.0004_project_validation_profile. New projects in the UI and
admin default to No supported checks. Existing projects inherit runner
settings until explicitly changed. Keep sync available and require a full
receipt for the selected recipe and candidate before delivery. The new
recipe discovers tests under tests/ with root and src/ imports. It has
no database, network access or package setup.

Docker passed 1,159 application tests and 173 final focused tests. The
1,056 runner and 393 executor tests had 23 skips in total. Migrations,
Django, Black, Ruff, mypy, shell and workflow checks passed. Chromium
verified [Projects](screenshots/validation/projects-desktop.png),
[mobile editing](screenshots/validation/checks-mobile.png), inherited
and explicit choices, stale edits, navigation and deletion. The qualified
worker passed [PyPA sampleproject](https://github.com/pypa/sampleproject/tree/621e4974ca25ce531773def586ba3ed8e736b3fc)
offline and rejected broken and empty variants.
The worker's Django run covered 2,776 tests with 45 skips.
All nine Vibearr checks, packaging, worker restart and the isolated
browser proof passed.

Both Sol reviews passed after fixes to relative imports, browser
dependencies, legacy selection and typing. Astra approved the final diff,
worker evidence and browser captures. Project tests can be incomplete
or misleading. Drain active work before upgrading because the installed
recipe digest changes.

### MR 07 · Publish tested changes through an authorized GitHub fork

Apply projects.0005_project_fork for one optional Fork URL. The runner
verifies and pins an existing writable fork of the upstream repository.
Read from upstream and publish only the leased task branch to the fork.
Keep PR creation, limits and human merge verification on upstream. Check
fork settings against stored GitHub tokens and retained versions.

Docker passed 1,198 application tests plus 94 focused checks, Django,
migration drift, Black, Ruff, mypy, shell and workflow validation.
The 1,069 runner and 393 executor tests had 23 skips. The 314 targeted
tests and final 162 acceptance and delivery tests passed. Local bare Git
repositories proved upstream remained unchanged after lost push and PR
responses. Chromium verified navigation, deletion, stale edits and hidden
URL correction on [desktop](screenshots/fork-delivery/projects-desktop.png)
and [mobile](screenshots/fork-delivery/fork-mobile.png).

Sol approved after fixing fork-only ref lookup, final identity checks,
credential redaction and failed-run acceptance. Astra reviewed the complete
diff, tests and screenshots. GitHub resolves names separately from checks.
A concurrent rename may require operator reconciliation. Restore a missing
credential key before editing. The existing factory base refresh still
performs one provider lookup under lock. No live publication was run.

### MR 08 · Repair verified pull requests after a failure or requested change

Apply work_queue.0003_queueitem_followup. Reuse the original issue,
existing PR and tested branch for bounded repairs. Freeze each verified
maintainer request or failed Actions run once, with at most two attempts
across distinct events. Recheck permissions, feedback, source and the
owned head before acting. After an uncertain push, reconcile by reading
the PR. Respect provider cooldowns and never create a second PR.

Docker passed 1,216 application tests, 250 focused tests and the four-service
unit and packaging checks with 388 Django, 1,113 runner and 393 executor
tests (36 skips). The final 131 runner tests, Black, Ruff, mypy, ShellCheck,
actionlint, Django and migration checks passed. Bare Git fixtures covered
same-repository and fork pushes, cancellation and restart. Browser tests
covered navigation, deletion, capacity, pause and resume on
[desktop](screenshots/pr-followup/repair-desktop.png) and
[mobile](screenshots/pr-followup/queue-mobile.png).

Three independent Sol reviewers approved the corrected feedback,
authorization and recovery paths. Astra passed the final review. Actions
failures need an explicit PR association, which some fork runs omit.
Changed sources or bases stop repairs. Lost read access or a deleted ref
after a push can require manual reconciliation. No live publication.

### MR 09 · Rotate eligible projects and protect new prompts at dispatch

Use the existing queue and runner slot. Within each priority, prefer
verified repairs and rotate projects by their last claim. Explain current
waits in Queue and Activity. Recheck both usage windows, source, credentials,
processing controls and deadlines immediately before a new native prompt.
Supervise active work without starting a replacement when usage is blocked.
Keep immutable operation identities and require evidence before retirement.
No migration or configuration change.

Docker passed 1,241 application tests, 112 focused application tests,
1,131 runner and 393 worker tests (23 skips) and 596 final focused runner
tests. Django and migration checks, Black, Ruff, mypy, ShellCheck and
actionlint passed. Chromium covered navigation, deletion, budget and
schedule waits, active work and held items on
[desktop](screenshots/scheduling/schedule-queue-desktop.png) and
[mobile](screenshots/scheduling/active-activity-mobile.png).

Two independent Sol reviewers approved the scheduling, UI and runner changes
after remediation. Astra passed final review. A change to processing controls
can still hold work until the next poll. A held request keeps its original
deadline, and an unconfirmed dispatch still requires reconciliation. No live
provider or public GitHub activity.

### MR 10 · Discover incoming pull requests without granting coding access

Extend the existing GitHub poller and queue with fork-aware, read-only
PR discovery. Coalesce updates, exclude our own deliveries, and withdraw
drafts or closed PRs only after a complete scan. Preserve prior review
outcomes and isolate review rows from coding and admin edits. Apply
projects.0006_project_review_prs and work_queue.0004_queueitem_pull_number.
Review PRs defaults off and stays hidden until MR 11.

Docker ran 1,426 application and deployment tests with 13 skips and no
failures. Migration drift, Django checks, Black, Ruff, mypy, ShellCheck
and actionlint passed. Chromium covered navigation, deletion, filtering
and five simulated GitHub syncs including a fork, three heads and draft
transitions in [Queue](screenshots/pr-discovery/reviews-mixed-desktop.png),
on [mobile](screenshots/pr-discovery/reviews-queue-mobile.png) and on
[Projects](screenshots/pr-discovery/reviews-discovery-desktop.png).

Both independent Sol reviewers approved the corrections. Astra passed the
final review. Both workflows share the project lease and retry deadline.
A full ten-page PR list waits for a complete scan, leaving existing review
rows untouched. The original controller can still recover an owned run
and replay its exact completion. No live review or publication.

### MR 11 · Run private pull request reviews with read-only source

Enable Review PRs per monitored project. Fetch bounded, immutable text diffs
through upstream read access, run a tool-disabled reviewer, and bind its
private report to the claim, PR revision and qualified worker. Keep coding
and publication out of review claims. Share runner capacity, retry only the
selected failed revision and retain reports in History. No schema change.
Rebuild and requalify the worker. The selected provider and model still need
separate live acceptance, including input size and truncation checks.

Docker checks passed for 1,483 Django tests (13 skips), 400 executor tests
(21 skips), 1,152 runner tests (both skips passed in the CLI image), three isolated distribution
installs, migration drift, Django checks, Black, Ruff, mypy, ShellCheck,
actionlint and worker qualification across restarts. Chromium verified
[Projects](screenshots/private-reviews/private-projects-desktop.png),
[History](screenshots/private-reviews/private-history-desktop.png),
[mobile review](screenshots/private-reviews/private-report-mobile.png),
retry, operations and deletion. GitHub and model responses were fixtures.

Three independent Sol reviews and Astra approved after fixes to isolation,
package imports, patch verification, credential scope, orphaned uploads,
replay, cancellation races and rate limits. The [review API](runner-run-api.md)
documents text-only limits and HTTP timeouts. No live review or GitHub write.

### MR 12 · Show current PR findings with pinned citations and dismissal

Link Projects to current Findings grouped by PR. Show impact, evidence
and a citation to the reviewed head or the verified comparison base.
Copy a citation as plain text or dismiss repeated path, impact and
evidence without changing History. Apply runner_control.0003_findingdismissal.

Disposable Docker checks passed with 1,508 Django tests (13 skipped),
migration drift, system checks, Black, Ruff, mypy, ShellCheck and actionlint.
Chromium verified [Projects](screenshots/findings/findings-projects-desktop.png),
[Findings](screenshots/findings/findings-all-desktop.png), [mobile filtering](screenshots/findings/findings-filtered-mobile.png),
copy including LAN fallback, dismissal, History, operations and deletion.

Independent Sol and Astra reviews passed after fixing credential redaction,
evidence-sensitive deduplication and citations for removed and renamed files.
Old reports missing comparison paths keep those findings in History only.
No live provider calls or GitHub publication.

### MR 13 · Post one GitHub review when the project authorizes feedback

Keep PR reports private by default. A future review can share up to three
fixed, line-specific suggestions per head. Limit attempts across projects
to three per upstream repository in 24 hours. Only the trusted runner can
submit a COMMENT. Apply projects.0007_project_publish_reviews.

Disposable Docker checks passed with 1,547 Django tests (13 skipped),
migration drift, system checks, 400 executor tests (21 skipped), 1,170
runner tests (2 skipped) and 72 focused tests after runner refinements.
Worker restart, isolation, styles, types, shell and workflow checks passed.
Chromium verified the [editor](screenshots/pr-feedback/feedback-editor-desktop.png),
[posted review](screenshots/pr-feedback/feedback-posted-desktop.png),
[withheld feedback](screenshots/pr-feedback/feedback-history-mobile.png),
stale tabs, operations and deletion. GitHub and provider responses used fixtures.

Two independent Sol reviewers and Astra approved after fixes for stale
authorization, private prose, dismissal, lost receipts and duplicate posts.
A full first page of 100 reviews holds feedback. Authorization and the GitHub
write cannot be atomic. See [review limits](runner-settings.md#optional-github-review-feedback).
Live publishing remains untested.

### MR 14 · Analyze pinned Python calculations privately

Queue at most one scan per UTC day under the existing schedule and budget.
Pin up to eight Python files to one commit. Require a qualified read-only
reviewer and an offline check before marking a calculation reproduced.
Keep reports in History and Findings. Analysis has no GitHub write path.
Apply projects.0008_project_analysis and work_queue.0005_queueitem_analysis.
The project editor switch follows in MR 15.

Disposable Docker passed 1,607 Django tests (13 skipped), 403 executor
tests (21 skipped), 1,191 runner tests (2 skipped), three distribution
installs, migration checks, Black, Ruff, mypy, ShellCheck and actionlint.
Worker isolation and restart checks passed. The installed check reproduced
the empty-input crash and rejected both a corrected formula and a nonempty
input. Chromium verified [Findings](screenshots/analysis/analysis-findings-desktop.png),
[History](screenshots/analysis/analysis-history-mobile.png), dismissal, Queue,
operations and deletion. After the last pause fix, 62 targeted Django tests
and 40 portable tests passed.

Three independent Sol reviewers and Astra approved after fixes to role
qualification, reserve enforcement, calculation matching, dismissals,
deletion and pause handling. Verification covers only the documented
simple arithmetic and list formulas. End-to-end impact and performance
remain unverified. No live coding, GitHub posting or deployment.

### MR 15 · File verified calculation failures on GitHub when authorized

Add Analyze project and a separate, default-off GitHub filing choice for
future scans. Apply projects.0009_project_file_issues. After a verified
private report, recheck scan evidence, authority, dismissals, issue and PR
history, branch and permissions. Reserve one dispatch per finding and one
per upstream repository in 24 hours. Fix issues uses ordinary discovery
and selection. Human merging is unchanged.

Docker ran 1,660 Django tests (13 skipped), 403 executor tests (21 skipped)
and 1,219 runner tests (2 skipped). Migrations, Django checks, Black, Ruff,
mypy, ShellCheck, actionlint and Chromium operations and deletion passed.
Controlled fixtures recovered an accepted issue after two failed result
requests and restart without posting again. Chromium verified the
[settings](screenshots/issue-filing/filing-editor-desktop.png),
[confirmed issue](screenshots/issue-filing/filing-posted-mobile.png) and
[unconfirmed delivery](screenshots/issue-filing/filing-unknown-desktop.png).

Three independent Sol reviewers and Astra approved after fixes for credential
separation and redaction, malformed switches, pagination, last-minute access
changes and interrupted reporting. Requires upstream push and issue access.
Stops if six pages of 50 cannot establish complete history. Only supported
calculation failures qualify. The posting check and GitHub write cannot be
atomic. No live provider or external publication was used.

The first combined release check exposed a packaging defect in `4d11d78`.
The standalone runner now validates saved findings without the optional
executor. Native work still requires a qualified worker. All 28 filing
tests passed with the executor absent. The installed runner suite passed
both with and without it. Docker reran 1,660 application tests, 403 executor
tests, 1,221 runner tests, all three distribution tests and the static checks.
The new path checks agreed with the old checks on 77,354 inputs.
Independent Sol re-review and Astra final review passed.

### MR 16 · Show workflow status and outstanding work in Projects

Filter Projects by name, repository, workflow and state. Show the latest
run or issue decision, outstanding Vibearr PRs, findings, and a current
reason for waiting. Keep Queue bookmarks and version-checked monitoring
controls. Use saved evidence for links and counts. No schema change.

A Docker scenario exercised all three workflows across ten projects.
It paused a review, recovered a lost issue response without a second POST,
sent the issue through ordinary intake, and withheld a second filing after
access was revoked. Five runs across three of the projects used fixture
providers and GitHub transports. The remaining projects exercised discovery
and eligibility. No live provider sessions or external posts.

Docker ran 1,689 application and deployment tests (13 skipped) and 392
focused tests after refining the assignment and design messages. Migration
drift, Django checks, Black, Ruff, mypy, ShellCheck and actionlint passed.
Chromium verified [ten projects](screenshots/overview/overview-all-desktop.png),
[outstanding PRs](screenshots/overview/overview-pulls-mobile.png),
[combined filters](screenshots/overview/overview-filtered-mobile.png),
[decision links](screenshots/overview/overview-selection-desktop.png),
navigation, monitoring changes, deletion and narrow screens.

A disposable PostgreSQL upgrade applied all 13 forward migrations from the
canonical baseline. It preserved 3 projects including one archived project,
9 queue entries, runner settings and both budget reserves. New GitHub
posting options stayed off. The [upgrade guide](docker-operations.md#drain-backup-and-upgrade)
covers drain failures, protected backups and restricting live acceptance.

Three independent Sol reviewers and Astra approved the corrected wait
reasons, redaction, delivery status, History links and upgrade guidance.
Projects shows one representative reason for waiting. Use Queue for
individual items. If redaction fails, the list hides names, branches,
repository and PR links, while retaining counts and status. Outstanding
PRs can include unconfirmed closures.

## Roadmap handoff

The original roadmap ended with `feature/mr-16-overview`. Keep the Docker
engineering report with its exact commit. The handoff recorded no deployment or
external publication.

Follow-up #203 covers weekly draining, and #185 retires the standalone queue CLI.

Apply migrations and requalify the installed worker before any separately
approved live acceptance. Account, provider, GitHub and human merge checks are
tracked in the [release status](plan-status.md).
