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
| 06-browser-login | 05 | Done | [#212](https://github.com/innateessence/viberr/pull/212) `577f35f` → `f8ac757`. Sol, security and Astra passed. 134 PostgreSQL, 3,494 integrated (45 skipped), browser restore and lint passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50709301517) green. Verified squash tree. No live sign-in. |
| 07-account-budgets | 06 | Done | [#213](https://github.com/innateessence/viberr/pull/213) `c7d6a0b` → `cd5646c`. Sol and Astra passed account budgets and refill history. 3,538 integrated (45 skipped), lint, Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50713350218) green after unchanged worker OOM retry. Verified squash tree. Verify the legacy login locally before use. |
| 08-project-access | 03, 05 | Done | [#214](https://github.com/innateessence/viberr/pull/214) `480c323` → `2ffdaae`. Sol, security and Astra passed. 3,586 integrated (45 skipped), 21 Chromium cases, key isolation and restored worker passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50719721147) green after unchanged timeout retry. Verified squash tree. The unscoped claim endpoint now returns 410. |
| 09-private-fixes | 08 | Done | [#215](https://github.com/innateessence/viberr/pull/215) `f662997` → `016b025`. Sol, security and Astra passed private results and recovery. 3,617 integrated (45 skipped), 1,258 portable, 21 Git, 2 packaging, 707 UI and 329 recovery checks passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50727851772) green. Verified squash tree. |
| 10-shared-runner | 07, 09 | Done | [#216](https://github.com/innateessence/viberr/pull/216) `edd93d2` → `82d0457`. Sol and Astra passed shared routing, turns and recovery. 3,677 integrated (45 skipped), 1,274 portable, 21 Git, 2 packaging, Chromium and restore passed. [Four checks](https://github.com/innateessence/viberr/actions/runs/50731752760) green after unchanged worker retry. Verified squash tree. Migration leaves processing off. |
| 11-task-models | 10 | Astra Final Review | `d895dc6` on 10. Sol and Astra cleared workflow selection, approvals, deletion, recovery, history, malformed machine data and the restore validator. 3,708 integrated (45 skipped), 1,288 worker portable, 21 Git, 2 packaging, lint, drift, types and Chromium passed. Recovery preserved profiles and credentials, rejected retired tokens and requalified the worker. |
| 12-fix-review | 11 | Astra Final Review | `5955d97` on 11. Sol rechecks and Astra cleared consent, role grants, opt-out, credential rotation and restart. Mixed providers rejected, repaired, rechecked and approved a private fix. Worker passed 3,731 integrated (45 skipped), 1,295 portable, 21 Git, 2 packaging. 419 focused, 212 project, 170 runner, Chromium, lint, types, drift, restore and requalification passed. |
| 13-diagnostics | 12 | Pending | Explain decisions and capacity. |
| 14-qualification | 13 | Pending | README, guides, install, upgrade and recovery. Check recurring GitHub worker memory events (#213, #216) and installed verification timeouts (#214) without relaxing safeguards. |

## Release

Started from `8814fc3` with plan through `4ce7823`. No release deployed.
Preserve the installation's Compose override. Keep processing disabled.
Live provider acceptance and activity on monitored repositories are separate.
