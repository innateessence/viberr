# Shared runner rollout

See the [14-MR plan](shared-runner-plan.md). Each row names a branch under
`feature/shared-`. Done requires independent Sol review, Astra's final pass,
the required checks and a verified merge. Deployment is tracked separately.

| MR and branch | Needs | State | Handoff |
| --- | --- | --- | --- |
| 01-shell | — | Astra Final Review | Dark shell, V and navigation. Fixed stale branding, keyboard coverage and unsafe browser writes. Broad tests caught a conflict with escaping checks. Kept those checks and moved the decorative V to CSS. 56 affected tests, 14 Chromium tests, static checks and both browser modes passed. [Desktop](screenshots/shared-01/projects-desktop.png) · [Mobile](screenshots/shared-01/navigation-mobile.png). Awaiting exact revision checks and merge. |
| 02-dashboard | 01 | Pending | Stored evidence and rolling contribution counts. |
| 03-workspace | 02 | Pending | Project and task pages. |
| 04-discovery | — | Remediation | New 900s default, idle import and credential checks. 197 focused tests passed. Sol found two more races involving expired jobs. Recheck recovery with fresh queued work and lock contention. Refresh browser captures on 01. |
| 05-connections | 01, 04 | Pending | Scoped connections and safe access tests. |
| 06-browser-login | 05 | Pending | Managed browser authorization. |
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
