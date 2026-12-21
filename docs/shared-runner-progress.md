# Shared runner rollout

See the [14-MR plan](shared-runner-plan.md). Each row names a branch under
`feature/shared-`. Done requires independent Sol review, Astra's final pass,
the required checks and a verified merge. Deployment is tracked separately.

| MR and branch | Needs | State | Handoff |
| --- | --- | --- | --- |
| 01-shell | — | Done | [#207](https://github.com/innateessence/viberr/pull/207) `9fca703` → `bfc9f75`. Dark shell, V and keyboard navigation. Sol and Astra passed. 3,399 tests (45 skipped), 14 Chromium cases and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50686229825) green after unchanged worker retry. Verified squash tree. [Desktop](screenshots/shared-01/projects-desktop.png) · [Mobile](screenshots/shared-01/navigation-mobile.png). |
| 02-dashboard | 01 | Astra Final Review | Dashboard, confirmed receipts, gates and read-only eligibility. Sol cleared follow-up locking. 724 targeted and 3,451 integrated tests (45 skipped), 15 Chromium cases, 320–1240px layouts and combined Docker operations with recovery passed. Preparing on `bc3410e`. |
| 03-workspace | 02 | Astra Final Review | Sol cleared receipts, wait states, pagination and read-only redaction. 384 focused tests, 18 Chromium cases, 3,462 integrated tests (45 skipped), drift, lint and types passed on stack `0c704bf`. Publish after 02. |
| 04-discovery | — | Done | [#208](https://github.com/innateessence/viberr/pull/208) `f95022d` → `e955695`. Idle discovery and 900s default, existing intervals retained. Sol and Astra passed lease and retry fixes. 201 focused, 3,417 tests (45 skipped), migration, Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50690430117) green. Verified squash tree. [Settings](screenshots/shared-04/settings-mobile.png) · [Health](screenshots/shared-04/health-desktop.png). |
| 05-connections | 01, 04 | Done | [#209](https://github.com/innateessence/viberr/pull/209) `485dc17` → `bc3410e`. Scoped grants and read-only checks. Sol code, security and Astra passed. 242 focused, 3,437 tests (45 skipped), Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50693334567) green. Verified squash tree. [Connections](screenshots/shared-05/connections-mobile.png) · [Models](screenshots/shared-05/ollama-models-desktop.png). |
| 06-browser-login | 05 | Astra Final Review | Sol and security cleared login and durable disconnect. 134 PostgreSQL, 227 standalone and 3,494 integrated tests (45 skipped) passed. Chromium no-login, installed wheel and full Docker recovery passed. Final test guard checked on stack `e693817`. No live sign-in. |
| 07-account-budgets | 06 | Remediation | 110 PostgreSQL, 119 login, 160 gate and 146 UI cases plus Chromium passed. Sol is reviewing the merged changes locally. Address CLI duplicate subscriptions. Legacy files require offline verification. |
| 08-project-access | 03, 05 | Remediation | Modes and per-action approvals. 125 UI, 19 browser, 406 queue, 101 publication and 94 authority checks passed. Fix first-sync owner binding and reconciliation. Integrate 07 identity checks for full review. Private fixes held for 09. |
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
