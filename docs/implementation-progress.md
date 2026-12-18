# Vibearr implementation progress

See the [MR roadmap](project-monitoring-plan.md) for scope and acceptance
criteria. Each branch builds on the previous reviewed branch. Done means
the engineering checks and both reviews passed. Humans merge the branches.
Live acceptance and deployment remain separate.

| MR | Scope | Needs | Status | Branch |
| --- | --- | --- | --- | --- |
| 01 | Simplify Coding Runners | — | Done | `feature/mr-01-runner-settings` |
| 02 | Separate monitoring from issue fixes | — | Pending | — |
| 03 | Make Projects the home screen | 02 | Pending | — |
| 04 | Select actionable issues | 02 | Pending | — |
| 05 | Track and limit outgoing PRs | 04 | Pending | — |
| 06 | Validate a second codebase | — | Pending | — |
| 07 | Publish via a fork | 05, 06 | Pending | — |
| 08 | Repair our own PRs | 07 | Pending | — |
| 09 | Share available capacity | 08 | Pending | — |
| 10 | Discover incoming PRs | 02 | Pending | — |
| 11 | Run private reviews | 10 | Pending | — |
| 12 | Show actionable findings | 03, 11 | Pending | — |
| 13 | Publish authorized reviews | 05, 12 | Pending | — |
| 14 | Analyze the base branch | 06, 09, 12 | Pending | — |
| 15 | File verified issues | 05, 14 | Pending | — |
| 16 | Integrate Projects across workflows | 08, 09, 13, 15 | Pending | — |

### MR 01 · Simplify the coding runner editor

Remove the execution section and its six inputs. Use model defaults on create
and preserve protected values on edit, including concurrent updates. No schema
change. Project overrides still apply.

Docker unit and packaging checks passed. After remediation, 148 focused tests,
migration drift, Django checks, Black, Ruff and mypy passed. Chromium verified
create and edit on [mobile](screenshots/runner-settings/runner-add-mobile.png)
and [desktop](screenshots/runner-settings/runner-edit-desktop.png).

Sol approved after the settings lock and invalid policy fallback fixes.
Astra approved the complete change and browser evidence.

## Handoff

Next is MR 02. Preserve the existing Compose port change outside the branch.
