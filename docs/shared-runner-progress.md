# Shared runner rollout

See the [14-MR plan](shared-runner-plan.md). Each row names a branch under
`feature/shared-`. Done requires independent Sol review, Astra's final pass,
the required checks and a verified merge. Deployment is tracked separately.

| MR and branch | Needs | State | Handoff |
| --- | --- | --- | --- |
| 01-shell | — | Done | [#207](https://github.com/innateessence/viberr/pull/207) `9fca703` → `bfc9f75`. Dark shell, V and keyboard navigation. Sol and Astra passed. 3,399 tests (45 skipped), 14 Chromium cases and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50686229825) green after unchanged worker retry. Verified squash tree. [Desktop](screenshots/shared-01/projects-desktop.png) · [Mobile](screenshots/shared-01/navigation-mobile.png). |
| 02-dashboard | 01 | Astra Final Review | Dashboard, receipts, gate reasons and read-only eligibility. Sol cleared follow-up locking. Docker passed 724 targeted and 3,451 integrated tests (45 skipped), 15 Chromium cases and 320–1240px layouts. Confirm integrated operations and publish after 05. |
| 03-workspace | 02 | In Progress | Workspace screens and navigation on reviewed 02 (`0020fc6` local stack). Verify waiting tasks, history links, filters and mobile layouts. |
| 04-discovery | — | Astra Final Review | 900s new default, idle import skipping and recovery. Sol cleared lease and retry fixes. 201 focused and 3,417 combined tests (45 skipped), static checks, drift and Chromium passed. [Settings](screenshots/shared-04/settings-mobile.png) · [Health](screenshots/shared-04/health-desktop.png). Verify GitHub checks. |
| 05-connections | 01, 04 | Astra Final Review | Sol and security review passed. 3,435 tests (45 skipped) before final cache and browser cases. 242 targeted, drift, static checks, desktop and mobile picker round trip, full Docker operations with backup and restore passed on the local stack. Ready after 04. |
| 06-browser-login | 05 | In Progress | On reviewed 05 (`be1a4cb`). Check supported Codex and Claude authorization, cancellation and account isolation with fixtures. Bring in final 05 presentation changes before integration. |
| 07-account-budgets | 06 | Pending | Subscription budgets and reset history. |
| 08-project-access | 03, 05 | Pending | Modes, allowed profiles and write permissions. |
| 09-private-fixes | 08 | Pending | Private changes and validation evidence. |
| 10-shared-runner | 07, 09 | Pending | One slot, priority, optional turns and weekly drain. |
| 11-task-models | 10 | Pending | Per-workflow connections and models. |
| 12-fix-review | 11 | Pending | Independent review of fixes. |
| 13-diagnostics | 12 | Pending | Explain decisions and capacity. |
| 14-qualification | 13 | Pending | README, guides, install, upgrade and recovery. |

## Release

Started from `8814fc3` with plan through `4ce7823`. No release deployed.
Preserve the installation's Compose override. Keep processing disabled.
Live provider acceptance and activity on monitored repositories are separate.
