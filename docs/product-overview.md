# Viberr at a glance

Viberr is a self-hosted \*arr app for autonomous development on GitHub.
Add the repositories you care about, choose what Viberr can do on each
one, and use spare capacity from Codex, Claude Code or OpenCode with an
operator-provided Ollama server. Once the runtime and account are accepted,
Viberr can work independently within each project's configured permissions.
**Humans decide whether to merge and perform every merge.**

## Three workflows per project

Choose any combination on the project editor, then turn on **Monitored** to
enable discovery. New projects start in **Observe** with monitoring and all
three workflows off. **Pause**
stops discovery and new automatic claims, and the runner checks the pause
during active work. **Resume** keeps your workflow and publication choices.
Manual submissions can be queued while monitoring is off. An approved managed
runner claims manual work under the same project access and publication rules.

| Mode | What Viberr can do |
| --- | --- |
| **Observe** | Discover candidates for enabled workflows without model calls or GitHub writes |
| **Private** | Let approved runners fix issues, review PRs and analyze the project, and save results in Viberr |
| **Contribute** | Run approved workflows and allow each explicitly enabled GitHub write through its approved publication connection |

Select and confirm the allowed runners in **Projects**. The editor shows which
accounts can receive source and where approved GitHub writes can go. A changed
runner identity, model account, Ollama connection or GitHub source credential
requires fresh confirmation. Private fixes need approved source access and
supported checks. Enable **Open and maintain Viberr pull requests** in Contribute to
allow future fixes to open PRs through an approved publication connection.

| Workflow | Watches | Produces |
| --- | --- | --- |
| **Fix issues** | Open GitHub issues | A validated private change or, when explicitly enabled and authorized, a tested PR |
| **Review PRs** | Open, non-draft pull requests | Private reports and optional GitHub review comments |
| **Analyze project** | The base branch on a schedule | Private reports and optional GitHub issues for reproduced crashes |

### 1. Fix issues

Viberr applies the project’s author, backfill, label, assignment and competing PR
rules before a GitHub issue can receive a private assessment. By default new
issues from the repository owner are eligible for consideration. In **Private**
or **Contribute**, an approved runner assesses the issue and its recent comments
before fix intake. It can recommend proceeding, ask for clarification or skip
the issue. Projects summarizes current waits and **History** links to the attempt.

Viberr combines explicit `Depends on:` directives with clearly supported
same-repository prerequisites. A verified merge releases a dependency for an
unchanged issue. Edits make the assessment stale and block implementation.
[Issue assessment](runner-settings.md#issue-assessment).

Select **Automatic** to let intake determine setup and checks from the pinned
repository and issue. The worker verifies approved inputs and runs fresh
offline checks on the exact candidate. A suitable issue can proceed to
implementation and bounded repair. Check **Queue** for holds and **History**
for observed outcomes. Open a **Fixed privately** attempt to see its candidate
commit, trusted checks and retained redacted diff. Private fixes stay in Viberr and do not add to
Dashboard's GitHub contribution counts. GitHub delivery
requires passing checks, publication access and room under the open PR limit,
which defaults to one. Viberr can push to an authorized fork and open the PR
upstream. Independent work can continue while a human reviews the PR.
[Issue selection and delivery](github-work-selection.md).

Projects using Automatic checks can opt in to retain up to three packages
already declared as evidence in the accepted checks. Operators can retrieve
available packages from **History** after successful independent verification.
[Configure and download build outputs](docker-operations.md#build-downloads).

### 2. Review PRs

Viberr reviews existing and newly opened PRs, including contributions from forks.
Drafts become eligible when marked ready. If several commits arrive while a
review is waiting, it reviews the latest revision. Private reviews use GitHub
read access and an isolated reviewer with tools disabled.

Review findings explain what could break, where and how to verify it. **History**
keeps private review attempts with the exact base and head commits, including
clean reviews.
**Findings** shows current feedback by project and PR, with impact, evidence
and links to the reviewed lines. Copy a finding with its citation or dismiss
it to clear it from the active list. Turn on **Post reviews on GitHub** for a
project to share eligible feedback from future claims on its upstream PRs.
This switch defaults off and uses separate publication access. One eligible
review can post up to three fixed suggestions at verified code locations for
that head, with up to three attempts per upstream repository in a rolling 24 hours.
History keeps the full private report and shows the posting outcome.
[GitHub review feedback](runner-settings.md#optional-github-review-feedback).

### 3. Analyze project

Select **Python 3.12 unittest** under **Checks** to scan a project. Viberr
can queue one scan per project per UTC day. Each scan samples Python application
files at a pinned base-branch commit and saves the result privately in **History**.
**Findings** shows current reports with pinned code citations and verification
status. The isolated check can reproduce division-by-zero and index errors in
supported numeric calculations. Other crashes and performance observations
remain unverified. Sensitive details are withheld.

Turn on **File verified issues on GitHub** to let the trusted runner file an
issue for an eligible reproduced crash from a future claim. This switch defaults
off. The runner checks open and closed issues and active PRs before posting and
requires separate publication access to the upstream repository. Each upstream
repository gets at most one filing attempt per rolling 24 hours across projects.
History shows the outcome next to the private report. With **Fix issues** enabled,
a filed issue goes through ordinary discovery and selection before it can be
picked up for a fix. [Private analysis](runner-settings.md#private-project-analysis),
[GitHub issue filing](runner-settings.md#optional-github-issue-filing).

## A night with Viberr

Suppose you maintain a Python music server and follow a community player.

- **Music server** has all three workflows enabled and opts into **File
  verified issues on GitHub**. The isolated check reproduces a division-by-zero
  error in the calculation for an empty playlist. Viberr files the issue
  and, after it passes ordinary issue selection, opens a linked PR with a fix
  and regression test. With **Post reviews on GitHub** enabled, it also flags
  a separate playback regression in a contributor’s PR.
- **Community player** has only private PR reviews enabled. Viberr reviews
  six PRs and saves one finding without notifying the player’s contributors.

## Check work in Projects

Use **Search projects** to find a project by name or repository. Combine it
with **Workflow** and **State** to narrow the list. The workflow filter includes
paused projects with that workflow configured. Filter for attention to find
current failures, held work, uncertain posting outcomes, outstanding Viberr PRs
or active findings. The waiting filter shows projects with work waiting for a
runner or an eligibility check. The reason describes the affected work. Other
workflows or projects may still run.

When a project has saved run activity or an issue decision, its row shows the
latest event and links to the details. The last successful GitHub sync stays
visible separately, even while paused. Follow a pending or finding count to
**Queue** or **Findings**. The outstanding PR count includes deliveries whose
current GitHub state is unknown.
When saved records identify the upstream repository and PR number unambiguously,
the row links to the PR for human review. Check **Activity** for current task,
schedule and token reserve details, and **History** for completed work, skipped
issues and posting outcomes.

## Share coding capacity

The three workflows and issue assessments share one active task slot. Ready work
can proceed while other issues await assessment. High-priority work goes first.
Within each priority, verified PR follow-ups go first, then projects take turns
starting with the least recently claimed. For each task, the runner considers
eligible profiles by priority and any configured turns. A profile can select a
different account and model for each workflow. Schedules and subscription budgets
govern new prompts. An eligible draining subscription takes priority for that
task and keeps its five-hour reserve in force. [Runner settings](runner-settings.md).

Start with one project and keep processing disabled until the worker boot and
selected provider, account and model pass acceptance. See the
[discovery quickstart](../README.md#confirm-github-discovery) and
[release acceptance](plan.md#release-acceptance).
