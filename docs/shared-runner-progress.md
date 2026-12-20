# Shared runner rollout

See the [14-MR plan](shared-runner-plan.md). Each row names a branch under
`feature/shared-`. Done requires independent Sol review, Astra's final pass,
the required checks and a verified merge. Deployment is tracked separately.

| MR and branch | Needs | State | Handoff |
| --- | --- | --- | --- |
| 01-shell | — | Done | [#207](https://github.com/innateessence/viberr/pull/207) `9fca703` → `bfc9f75`. Dark shell, V and keyboard navigation. Sol and Astra passed. 3,399 tests (45 skipped), 14 Chromium cases and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50686229825) green after unchanged worker retry. Verified squash tree. [Desktop](screenshots/shared-01/projects-desktop.png) · [Mobile](screenshots/shared-01/navigation-mobile.png). |
| 02-dashboard | 01 | Astra Final Review | Dashboard, receipts, gates and read-only eligibility. Sol cleared follow-up locking. 724 targeted and 3,451 integrated tests (45 skipped), 15 browser cases, 320–1240px layouts and combined Docker operations with recovery passed. Publish after 05. |
| 03-workspace | 02 | Astra Final Review | Sol cleared receipts, wait states, pagination and read-only redaction. 384 focused tests, 18 Chromium cases, 3,462 integrated tests (45 skipped), drift, lint and types passed on stack `0c704bf`. Publish after 02. |
| 04-discovery | — | Done | [#208](https://github.com/innateessence/viberr/pull/208) `f95022d` → `e955695`. Idle discovery and 900s default, existing intervals retained. Sol and Astra passed lease and retry fixes. 201 focused, 3,417 tests (45 skipped), migration, Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50690430117) green. Verified squash tree. [Settings](screenshots/shared-04/settings-mobile.png) · [Health](screenshots/shared-04/health-desktop.png). |
| 05-connections | 01, 04 | Astra Final Review | Sol and security review passed. 3,435 tests (45 skipped) before final cache and browser cases. 242 targeted, drift, static checks, desktop and mobile picker round trip, full Docker operations with backup and restore passed on the local stack. Ready after 04. |
| 06-browser-login | 05 | Remediation | Browser review cleared account and disconnect fixes. 122 Django and 217 standalone cases, 25 CLI checks, Chromium and offline Claude callback fixture passed. Recheck abandoned CLI grants and revocation during worker activity on 03 stack. |
| 07-account-budgets | 06 | Pending | Subscription budgets and reset history. |
| 08-project-access | 03, 05 | In Progress | Modes, explicit access and write authority on reviewed 03 and 05 stack. Coordinate account identity with 06–07. Keep private coding held until 09. |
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
