# Vibearr implementation progress

See the [MR roadmap](project-monitoring-plan.md) for scope and acceptance
criteria. Each branch builds on the previous reviewed branch. Done means
the engineering checks and both reviews passed. Humans merge the branches.
Live acceptance and deployment remain separate.

| MR | Scope | Needs | Status | Branch and commit |
| --- | --- | --- | --- | --- |
| 01 | Simplify Coding Runners | — | Done | `feature/mr-01-runner-settings` · `aa077e8` |
| 02 | Separate monitoring from issue fixes | — | Done | `feature/mr-02-monitoring` · `a4591fb` |
| 03 | Make Projects the home screen | 02 | Done | `feature/mr-03-projects` |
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

### MR 02 · Separate project monitoring from issue fixes

Apply `projects.0002_project_monitoring` to copy Autonomous into both settings.
Keep first enablement, manual work and existing publication rights unchanged.
Both controls default off. Pausing blocks new claims and the next source check.
Use Projects for edits. Django admin displays these two settings read-only.

Docker passed 1,030 application tests, including migrations and concurrent
claims. The final copy passed 204 focused tests, Black, Ruff, mypy, migration
drift, Django and two-tab Chromium checks on
[mobile](screenshots/monitoring/project-create-mobile.png) and
[desktop](screenshots/monitoring/project-list-desktop.png).

Sol approved after stale-edit, pagination, partial-save and copy fixes.
Astra approved the final diff and browser evidence. A sync page taking over
ten minutes can expire its lease and be replayed on the next poll.

### MR 03 · Make Projects the home screen

Serve Projects at `/` and Queue at `/queue/`. Keep filtered bookmarks, CLI
and API access. Show last sync, pending work, conditional publication and
version-checked pause or resume. No schema change.

Docker passed worker qualification, restart, backup, restore and browser
smoke checks. The application suite ran 685 tests with 13 skips. After final
changes 183 targeted tests passed, as did style, types, migration and Django
checks. Chromium passed six navigation tests, deletion and project workflows on
[desktop](screenshots/projects/projects-home-desktop.png) and
[mobile](screenshots/projects/projects-home-mobile.png).

Sol approved the revised navigation, bookmark and error handling. Astra
approved the complete diff and captures. Publication still requires passing
checks and a runner with GitHub access.

## Handoff

Next is MR 04, including a check for revoked import credentials found during MR 03 review. Preserve the local Compose edit.
