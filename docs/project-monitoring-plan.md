# Vibearr implementation plan by merge request

This is the original workflow roadmap. See [current status](plan-status.md)
for the shared runner rollout and release requirements.

The [product overview](product-overview.md) describes three workflows. This
roadmap defines their scope and acceptance criteria across **16 merge requests (MRs)**.
The numbers indicate build order. Each MR gets its own branch, tests and human
review. Keep the existing four services, queue and single active runner slot.
See [implementation progress](implementation-progress.md) for recorded evidence.

| After | What you can try |
| --- | --- |
| MR 03 | Add a project, turn monitoring on and see work from the home screen. |
| MR 05 | Give Vibearr an issue on a supported repository you own and inspect the resulting PR. |
| MR 08 | Contribute through a fork and follow a PR through requested changes. |
| MR 12 | Monitor other projects and read private PR findings without notifying anyone. |
| MR 13 | Allow selected projects to receive concise GitHub reviews automatically. |
| MR 14 | Scan a preconfigured Python project and inspect private findings from its base branch. |
| MR 15 | Reproduce a bug, file an issue and, if eligible, open a linked fix automatically. |
| MR 16 | Check a night’s work across ten projects from one screen. |

These milestones describe behavior to demonstrate in isolated tests.
[Live acceptance](#live-acceptance) is separate. The **Needs** column lists
direct dependencies. For example, if fork delivery takes longer than
expected, private PR reviews can still proceed through MRs 10–12.

## 01–03 · Simplify project setup

| MR | Change | Needs | How we’ll know it works |
| --- | --- | --- | --- |
| 01 | **Simplify Coding Runners.** Remove Execution & delivery, its navigation link, policy JSON, command fields and three timeout inputs. | — | New runners use safe defaults. Editing a runner preserves saved values. Isolation, required checks and time limits still apply. |
| 02 | **Add project monitoring.** Migrate Autonomous to Monitored and Fix issues. Keep manual submissions separate. Add the other switches with their workflows. | — | Existing projects keep their behavior. New projects start unmonitored. Switching monitoring off stops automatic discovery and new automatic claims. No migration grants new publication rights. |
| 03 | **Make Projects the home screen.** Keep the compact table, sidebar and themes. Add monitoring controls, last sync, pending counts and links to the filtered Queue. | 02 | A user can add a repository, see what it can publish, pause monitoring and still reach the existing queue and CLI. |

MR 03 kept the Queue and CLI at that milestone. Follow-up #185 retires the
standalone queue CLI. The Queue and JSON API remain available.

## 04–08 · Fix issues

Build on the [existing issue rules](github-work-selection.md) and
[implementation workflow](software-factory-plan.md). Start on a repository
that the current worker can validate and the runner can push to.

| MR | Change | Needs | How we’ll know it works |
| --- | --- | --- | --- |
| 04 | **Decide which issues to fix.** Apply author, hold, backfill and dependency rules first. Check for active work and use intake to assess clarity and scope. Record reasons in History. | 02 | An actionable bug reaches the builder. A duplicate, question, competing PR or unresolved design decision produces no branch. Changed issues can be reconsidered. |
| 05 | **Limit and track outgoing PRs.** Recheck the issue, competing work, permissions and project limit before publishing. Link the tested PR to the issue and track open, closed and merged states. | 04 | One suitable issue produces one PR even after a lost response or restart. At the open PR limit, other projects keep running. Only a verified human merge unlocks dependent work. |
| 06 | **Validate a second codebase.** Add one tested, image-owned validation recipe for a non-Vibearr repository. Show unsupported projects clearly. | — | A representative external project passes its own checks. A broken change fails. Missing checks block delivery. No runner JSON editing is needed. |
| 07 | **Publish through a fork.** Distinguish the upstream target from the authorized fork. Push only to the fork and open the PR against upstream. | 05, 06 | Test with read-only upstream source access and a writable fork. Wrong owners, branches or commits block delivery. Retries find the same PR. |
| 08 | **Follow up on our PRs.** Detect relevant CI failures and maintainer change requests. Apply bounded repairs to the existing branch, rerun checks and update the PR. | 07 | One event triggers one attempt. Stop on closure, merge, unexpected branch changes or exhausted retries. Never push to a contributor’s branch. |

Demonstrate **MR 05** before expanding delivery beyond the Vibearr checks and
same-repository PRs. MRs 06 and 07 extend those capabilities independently.
New projects default to a limit of one outstanding Vibearr PR.

## 09–13 · Share capacity and review incoming PRs

| MR | Change | Needs | How we’ll know it works |
| --- | --- | --- | --- |
| 09 | **Share spare capacity.** Rotate among eligible projects at equal priority. Prefer follow-ups over new background work. Show the schedule, reserve or other reason a task is waiting. | 08 | A large backlog cannot monopolize the runner. Missing readings or either reserve being reached blocks new budgeted prompts. Work resumes when both windows allow it. |
| 10 | **Discover review candidates.** Extend polling and the queue with PR identity, base and head commits. Include existing open PRs, forks and drafts marked ready. Keep review tasks out of coding claims. | 02 | Three pushes while waiting leave one pending revision. Repeated syncs skip reviewed commits. Closed and draft PRs leave the queue. |
| 11 | **Run private reviews.** Enable Review PRs. Give the isolated reviewer read-only access to the recorded diff and relevant source. Skip repository scripts, building and delivery. Save the report in History. | 10 | Review a fork PR without a publication credential or GitHub write. A review-only project cannot start an old coding task. Recheck eligibility and revision before launch and reporting. |
| 12 | **Show findings.** Link Projects to a filtered list grouped by PR. Include impact, evidence, code links, Copy and Dismiss. | 03, 11 | Clean reviews stay in History. Repeated, dismissed, outdated, closed and draft findings stay out of the active list. |
| 13 | **Publish reviews when enabled.** Keep private as the default. The trusted runner rechecks the head, permissions and limits before posting one consolidated review. | 05, 12 | New actionable feedback appears once. Clean reviews, stale commits, repeat findings and sensitive reports produce no comment. Vibearr never approves or merges. |

## 14–16 · Analyze projects and bring the workflows together

| MR | Change | Needs | How we’ll know it works |
| --- | --- | --- | --- |
| 14 | **Analyze the base branch.** Run scheduled scans under the same budget. Use isolated checks to reproduce high-impact bugs or measure bottlenecks. Save evidence privately first. | 06, 09, 12 | A known crash yields a reproducible finding. A claimed optimization without measurements stays unverified. The scan cannot publish. |
| 15 | **File verified issues.** Enable Analyze project. Check open and closed issues, dismissed findings, active PRs and posting limits. File one report with impact and evidence. | 05, 14 | Rescans and retries create no duplicates. Sensitive or unverified findings stay private. Analysis alone stops at the issue. With Fix issues enabled, ordinary eligibility rules apply. |
| 16 | **Finish the Projects experience.** Add workflow status, outstanding PRs, findings, last activity and filters. Exercise all three workflows together across ten test projects. | 08, 09, 13, 15 | From Projects, see what ran, what needs attention and why work is waiting. Pausing, restarting and revoking access mid-run do not cause unauthorized or duplicate posts. |

## How we verify each MR

Use [disposable Docker checks](docker-operations.md#development-and-ci)
throughout. Include migrations with model changes and screenshots with visible
UI changes. Test stale claims, retries and permission changes where they
arise. Every publication path must recheck current authorization and reconcile
an uncertain response before trying again. No workflow merges or enables
auto-merge.

## Live acceptance

Keep live processing disabled until the actual worker and selected provider,
account and model qualify. Use the [release contract](vibearr-mvp.md) for
account renewal, recovery, failures and two dependent tasks with human merges.
Separately demonstrate fork delivery, private and authorized public reviews,
and analysis through issue creation on designated test repositories.

Leave extra language support, notifications and predictive token spending
for follow-up MRs once the three workflows have proved useful.
