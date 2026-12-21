# Shared runner rollout

See the [14-MR plan](shared-runner-plan.md). Each row names a branch under
`feature/shared-`. Done requires independent Sol review, Astra's final pass,
the required checks and a verified merge. Deployment is tracked separately.

The owner raised the development reserve to **40% remaining**. At or below
that level in any reported allowance window or explicit goal budget, stop
work, save the handoff and wait for the owner to resume. This supersedes
the original threshold and leaves the application's runtime budgets unchanged.

| MR and branch | Needs | State | Handoff |
| --- | --- | --- | --- |
| 01-shell | — | Done | [#207](https://github.com/innateessence/viberr/pull/207) `9fca703` → `bfc9f75`. Dark shell, V and keyboard navigation. Sol and Astra passed. 3,399 tests (45 skipped), 14 Chromium cases and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50686229825) green after unchanged worker retry. Verified squash tree. [Desktop](screenshots/shared-01/projects-desktop.png) · [Mobile](screenshots/shared-01/navigation-mobile.png). |
| 02-dashboard | 01 | Done | [#210](https://github.com/innateessence/viberr/pull/210) `4ae920c` → `92dde3a`. Dashboard, contribution receipts and read-only status. Sol and Astra passed. 724 targeted, 3,451 integrated tests (45 skipped), 15 Chromium cases and recovery passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50696234003) green on unchanged retry. Reproduced independent midnight scan in intake fixture, addressed in 08. Verified squash tree. [Desktop](screenshots/shared-02/dashboard-desktop.png) · [Phone](screenshots/shared-02/dashboard-mobile.png). |
| 03-workspace | 02 | Done | [#211](https://github.com/innateessence/viberr/pull/211) `2b85332` → `4ac0c2d`. Sol and Astra passed workspace and isolated credential fixture. 384 targeted, 18 Chromium and 3,462 integrated (45 skipped). [Four checks](https://github.com/innateessence/viberr/actions/runs/50705677429) green including packaging and restore. Verified squash tree. [Projects](screenshots/shared-03/projects-desktop.png) · [Queue](screenshots/shared-03/queue-phone.png). |
| 04-discovery | — | Done | [#208](https://github.com/innateessence/viberr/pull/208) `f95022d` → `e955695`. Idle discovery and 900s default, existing intervals retained. Sol and Astra passed lease and retry fixes. 201 focused, 3,417 tests (45 skipped), migration, Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50690430117) green. Verified squash tree. [Settings](screenshots/shared-04/settings-mobile.png) · [Health](screenshots/shared-04/health-desktop.png). |
| 05-connections | 01, 04 | Done | [#209](https://github.com/innateessence/viberr/pull/209) `485dc17` → `bc3410e`. Scoped grants and read-only checks. Sol code, security and Astra passed. 242 focused, 3,437 tests (45 skipped), Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50693334567) green. Verified squash tree. [Connections](screenshots/shared-05/connections-mobile.png) · [Models](screenshots/shared-05/ollama-models-desktop.png). |
| 06-browser-login | 05 | Astra Final Review | Sol and security cleared login, disconnect and worker fixture corrections. 134 PostgreSQL and 3,494 integrated (45 skipped), Chromium, worker restore and lint passed. 227 standalone at both UIDs plus installed package. Token reader tested with simulated service ownership inside worker. No live sign-in. |
| 07-account-budgets | 06 | Astra Final Review | Sol cleared identity, recovery, package isolation and test-only process fixture. 3,538 integrated Docker tests (45 skipped), drift, lint, types, Chromium and restore passed. 162 more passed at UID 1000 after fixture correction. Verify legacy login locally before use. |
| 08-project-access | 03, 05 | Astra Final Review | Sol code, security and Astra reviewed consent, ownership changes, recovery and isolated test keys. 3,586 Docker tests (45 skipped), drift, lint, types, 21 Chromium cases and restored worker passed. Verified 187 PostgreSQL tests without injected application keys after fixture correction. Stack after 07. |
| 09-private-fixes | 08 | Astra Final Review | Sol and security cleared preview scope, termination before retry and lost responses. `1be74d9` passed 3,617 Docker tests (45 skipped), drift, lint and types. 707 UI, 329 recovery and Chromium passed. Earlier restore passed 17 checks per boot. Repeat worker validation after 06 and 08 test corrections. |
| 10-shared-runner | 07, 09 | Remediation | Priority, turns, migration and retention on one supervisor. 77 UI plus Chromium, 180 retention and 822 app checks passed. Wire review cleared worker, paging and recovery fixes. Recheck follow-up observation and terminal receipts after 116 tests passed. Finish Activity fixes and run full Docker suite on corrected 09. |
| 11-task-models | 10 | Pending | Per-workflow connections and models. |
| 12-fix-review | 11 | Pending | Independent review of fixes. |
| 13-diagnostics | 12 | Pending | Explain decisions and capacity. |
| 14-qualification | 13 | Pending | README, guides, install, upgrade and recovery. |

## Release

Started from `8814fc3` with plan through `4ce7823`. No release deployed.
Preserve the installation's Compose override. Keep processing disabled.
Live provider acceptance and activity on monitored repositories are separate.
