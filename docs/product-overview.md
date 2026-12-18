# Vibearr at a glance

Vibearr is a self-hosted \*arr app for autonomous development on GitHub.
Add the repositories you care about, choose what Vibearr can do on each
one, and let it use spare Codex capacity. The goal is to take useful work
from discovery through implementation, testing and review without asking
you to approve each step. **Only a human can merge a pull request.**

## Three workflows per project

The plan is to let you enable any combination of these workflows.

| Workflow | Watches | Produces |
| --- | --- | --- |
| **Fix issues** | Open GitHub issues | A tested pull request for each issue worth solving |
| **Review PRs** | Open, non-draft pull requests | Private reports and optional GitHub review comments |
| **Analyze project** | The codebase on a schedule | GitHub issues for verified, high-impact problems |

### 1. Fix issues

Look through open issues and decide which ones have a clear, useful fix.
Respect the project’s author, label and dependency rules. Check whether
someone is already working on the problem or a PR already addresses it.
Skip duplicates, questions, unclear requests and work that needs a design
decision. Record the reason in Vibearr.

For a suitable issue, implement the change, run the project’s checks, review
the result and repair failures within the configured limits. If it passes,
open one focused PR linked to the issue. While a human considers the PR,
continue with independent work.

### 2. Review PRs

Review existing and newly opened PRs, including contributions from forks.
Pick up drafts when they’re marked ready. If several commits arrive while
a review is waiting, review only the latest revision.

Explain what could break, where and how to verify it. Skip routine praise,
style preferences and repeat comments. **History** keeps private review
attempts with the exact base and head commits, including clean reviews.
**Findings** shows current feedback by project and PR, with impact, evidence
and links to the reviewed lines. Copy a finding with its citation or dismiss
it to clear it from the active list. Turn on **Post reviews on GitHub** for a
project to share eligible feedback from future reviews on its upstream PRs.
GitHub feedback uses fixed suggestions at verified code locations. History
keeps the full private report and shows the posting outcome.

### 3. Analyze project

Look for important problems nobody has reported yet. Focus on failures
such as lost data, crashes, incorrect results and measurable performance
bottlenecks. Reproduce the bug or measure the performance impact before
filing an issue.

Check existing issues and PRs first. For each new, verified problem, file
one issue describing the impact, evidence and expected behavior. Keep
unconfirmed findings and suspected security vulnerabilities private.
If **Fix issues** is also enabled, the new issue goes through the same
selection rules as any other issue.

## A night with Vibearr

Suppose you maintain a music server and follow a community player.

- **Music server** has all three workflows enabled. Vibearr reproduces a
  crash when importing an empty playlist, files an issue and opens a linked
  PR with a fix and a regression test. With **Post reviews on GitHub** enabled,
  it also flags a separate playback regression in a contributor’s PR.
- **Community player** has only private PR reviews enabled. Vibearr reviews
  six PRs and saves one finding without notifying the player’s contributors.

In the morning, open **Projects** to see what ran, what’s waiting and which
PRs are ready for a human to merge. Follow a count to **Findings** or
**Queue**. **Activity** shows the current task and **History** explains
completed work and skipped items.

## Configure once, run autonomously

- **Projects** is the library. Choose the workflows and GitHub actions you
  authorize for each repository. Turn monitoring off to pause automatic
  work. Manual tasks remain available separately within project permissions.
- **Schedules and token budgets** protect capacity for your own work.
  For example, let Codex work overnight while reserving 30% of the five-hour
  allowance and 40% of the weekly allowance. If either reserve is reached
  or readings are unavailable, new prompts wait. An active prompt can finish.
  High-priority work comes first. Within a priority, verified PR follow-ups
  come first and projects take turns, starting with the least recently claimed.
  Queue shows task eligibility and current waits. Activity shows runner waits
  from current reports, including holds on new prompts during an active task.
- **Publication limits** keep a busy night from becoming a flood of issues,
  comments or PRs. Recheck the latest GitHub state before publishing and
  respect contribution guidelines. GitHub review posts are capped across
  projects that point to the same upstream repository. A human decides
  whether to merge each pull request.

## What exists today

The current app imports issues, accepts manual tasks through the UI and CLI,
and implements the [issue-to-PR workflow](software-factory-plan.md).
Projects is the home screen, with monitoring controls, sync history and links
to project work in Queue and current private findings.
[Runner settings](runner-settings.md) cover providers, accounts, schedules
and budgets. The [four Docker services](architecture.md) handle the UI,
storage, scheduling and isolated execution. Integrations include Codex,
Claude Code and OpenCode with an operator-provided Ollama server.

Turn on **Monitored** and **Review PRs** to queue private reviews, including for
fork contributions. Select a GitHub import credential in **Settings** and an
implementation model and GitHub read credential in **Coding Runners**. Reviews
read the recorded diff and relevant source in isolation. They can run on projects
without coding checks or publication access. Open **History** to see the report.
Optional [GitHub feedback](runner-settings.md#optional-github-review-feedback)
requires the separately selected publication credential.

[Private project analysis](runner-settings.md#private-project-analysis) can scan
the base branch of a preconfigured, monitored Python project. History keeps
each sampled revision and its result. Findings shows current reports with
pinned code citations and a verification status. The project editor and GitHub
issue filing for analysis are planned for a later release. See the
[MR roadmap](project-monitoring-plan.md) and [release status](plan-status.md).
