# Shared runner rollout

See the [14-MR plan](shared-runner-plan.md). Each row names a branch under
`feature/shared-`. Done requires independent Sol review, Astra's final pass,
the required checks and a verified merge. Deployment is tracked separately.

| MR and branch | Needs | State | Handoff |
| --- | --- | --- | --- |
| 01-shell | — | Done | [#207](https://github.com/innateessence/viberr/pull/207) `9fca703` → `bfc9f75`. Dark shell, V and keyboard navigation. Sol and Astra passed. 3,399 tests (45 skipped), 14 Chromium cases and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50686229825) green after unchanged worker retry. Verified squash tree. [Desktop](screenshots/shared-01/projects-desktop.png) · [Mobile](screenshots/shared-01/navigation-mobile.png). |
| 02-dashboard | 01 | Done | [#210](https://github.com/innateessence/viberr/pull/210) `4ae920c` → `92dde3a`. Dashboard, contribution receipts and read-only status. Sol and Astra passed. 724 targeted, 3,451 integrated tests (45 skipped), 15 Chromium cases and recovery passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50696234003) green on unchanged retry. Reproduced independent midnight scan in intake fixture, addressed in 08. Verified squash tree. [Desktop](screenshots/shared-02/dashboard-desktop.png) · [Phone](screenshots/shared-02/dashboard-mobile.png). |
| 03-workspace | 02 | Astra Final Review | Sol cleared receipts, wait states, pagination and read-only redaction. 384 focused tests, 18 Chromium cases, 3,462 integrated tests (45 skipped), drift, lint and types passed on stack `0c704bf`. Publish after 02. |
| 04-discovery | — | Done | [#208](https://github.com/innateessence/viberr/pull/208) `f95022d` → `e955695`. Idle discovery and 900s default, existing intervals retained. Sol and Astra passed lease and retry fixes. 201 focused, 3,417 tests (45 skipped), migration, Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50690430117) green. Verified squash tree. [Settings](screenshots/shared-04/settings-mobile.png) · [Health](screenshots/shared-04/health-desktop.png). |
| 05-connections | 01, 04 | Done | [#209](https://github.com/innateessence/viberr/pull/209) `485dc17` → `bc3410e`. Scoped grants and read-only checks. Sol code, security and Astra passed. 242 focused, 3,437 tests (45 skipped), Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50693334567) green. Verified squash tree. [Connections](screenshots/shared-05/connections-mobile.png) · [Models](screenshots/shared-05/ollama-models-desktop.png). |
| 06-browser-login | 05 | Astra Final Review | Sol and security cleared login and durable disconnect. 134 PostgreSQL, 227 standalone and 3,494 integrated tests (45 skipped) passed. Chromium no-login, installed wheel and full Docker recovery passed. Final test guard checked on stack `e693817`. No live sign-in. |
| 07-account-budgets | 06 | Astra Final Review | Sol cleared identity, recovery and package isolation. `040856d` passed 3,538 integrated Docker tests (45 skipped), including both standalone installs, drift, lint and types. Chromium and Docker restore passed. Verify legacy files offline. Publish after 06. |
| 08-project-access | 03, 05 | Astra Final Review | Sol code and security cleared transfers, discovery consent and resumed repairs. 321 scoped, 218 project, 137 portable and 21 Chromium cases passed. UTC rollover covered. Validating `4ff46eb`. Stack `adfaf5a` only adjusts the mobile screenshot. |
| 09-private-fixes | 08 | In Progress | Stacked on 08 at `4ff46eb`. Implement read-only private fixes, protected evidence, release of the slot and History. |
| 10-shared-runner | 07, 09 | Pending | One slot, priority, optional turns and weekly drain. |
| 11-task-models | 10 | Pending | Per-workflow connections and models. |
| 12-fix-review | 11 | Pending | Independent review of fixes. |
| 13-diagnostics | 12 | Pending | Explain decisions and capacity. |
| 14-qualification | 13 | Pending | README, guides, install, upgrade and recovery. |

## Release

Started from `8814fc3` with plan through `4ce7823`. No release deployed.
Preserve the installation's Compose override. Keep processing disabled.
Live provider acceptance and activity on monitored repositories are separate.
