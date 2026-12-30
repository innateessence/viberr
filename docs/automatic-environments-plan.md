# Automatic development environments

**Proposed work.** A project owner selects **Automatic**. Viberr reads the
repository, prepares the tools it needs, proves they work and uses them to
test the change. A second project can use different versions on the same
worker. Neither owner has to write a Viberr build plan or supply checksums.

**First milestone, MR 05.** Take an unfamiliar tool from an already trusted
package source, use it in a real offline build, and repeat with a different
version without changing Viberr or rebuilding the worker image. Choose the
second version after building the image.

**Second milestone, MR 11.** Start with only `PLAN.md` and an issue describing
a phone and watch app. Prove the complete development and verification path
on a disposable project. Keep the [live TokenTock trial](#live-trial) separate.

## What changes in the existing app

The [current Automatic flow](architecture.md) already has read-only intake,
isolated setup, frozen checks, repairs, independent verification and retained
evidence. Keep those. Today's intake prompt asks for exact releases from a
short list or a complete set of verified pins. In the live trial, Sol identified
the missing tools correctly but could only ask the operator to supply them.

1. **Discover.** Read the pinned source, CI, version files, manifests, locks,
   repository instructions and issue. Prefer the project's declared versions.
   Distinguish conflicting requirements from choices a developer can make.
   For a new repository infer a compatible starting set and the files the
   first change should add. Use only approved documentation.
2. **Prepare.** The agent proposes tools, dependencies, installation steps and
   checks. Trusted worker code resolves packages from approved sources, verifies
   bytes and records exact versions. Run installation and smoke tests in a
   clean, unprivileged scratch directory. Allow one bounded correction based
   on actual diagnostics within the existing repair and token limits.
3. **Build.** Freeze the working tool choices, mandatory commands and evidence
   before editing. Give the builder the verified versions, paths, commands and
   diagnostics. It can request builds through the worker. Keep downloaded
   executables and repository build scripts out of authenticated model sessions.
   Reconcile new or changed dependency inputs on each candidate.
4. **Verify and reuse.** Independently reconstruct the environment and rerun
   checks on the exact commit. Reuse verified downloads and valid project
   decisions. Discard writable state. Keep review, publication and human
   merge controls unchanged.

This extends **Automatic issue fixes**, including repairs and PR follow-ups.
Leave fixed profiles, supplied plans, read-only PR review and analysis behavior
intact. Keep the existing four services, shared queue, single execution slot,
budgets and schedules. No per-project containers, recipe editor, new scheduler
or persistent package service.

For example, a repo can specify a Node version and an unfamiliar CLI in its
lockfile. Viberr should prepare both and run the repository's commands on
Linux. Updating the CLI version in that repo should trigger a fresh resolution.
Adding a new package source, accepting a license or enabling a new trusted
verification method remains a separate decision. A repository cannot grant
itself any of those permissions.

## Parallel delivery

Give each row to a separate **GPT-6.2 Sol** implementer on an isolated
`feature/<branch>` branch. Numbers identify review units. **Needs** lists
direct dependencies. Start a row when its inputs are ready. Independent
reviews and fixture work can overlap implementation.

| MR | Branch | Needs | Sol assignment |
| --- | --- | --- | --- |
| 01 | `measure-build-environments` | — | Measure the real workload and test mobile rendering feasibility |
| 02 | `discover-environment-requirements` | — | Define what intake can request and what must be frozen |
| 03 | `resolve-publisher-artifacts` | — | Resolve and verify packages outside the built-in tool list |
| 04 | `prepare-project-workspace` | 01, 02, 03 | Install and probe a disposable offline environment |
| 05 | `automatic-environment-intake` | 04 | Connect discovery, setup, diagnostics and the builder |
| 06 | `resolve-locked-js-tools` | 04 | Support real npm dependency trees and CLI tools |
| 07 | `resolve-jvm-builds` | 04 | Support Gradle, Maven dependencies and Android SDK inputs |
| 08 | `reuse-project-environments` | 05 | Reuse valid setup decisions and recover interrupted work |
| 09 | `verify-mobile-screens` | 04 and a viable renderer from 01 | Qualify platform evidence and enforce it at review and delivery |
| 10 | `explain-project-setup` | 08 | Show preparation, evidence and recovery in Queue and History |
| 11 | `rehearse-project-bootstrap` | 06, 07, 09, 10 | Prove the integrated flow, update operator docs and record limits |

**Start three Sol agents together on 01, 02 and 03.** Agree on one example
request and expected result before they diverge. MR 04 owns the shared worker
integration. Once it lands, 05, 06, 07 and the feasible parts of 09 can run
in parallel. Start 08 as soon as 05 passes. Start 10 after 08. The general
feature can ship after 05, 08 and 10 pass together, even if mobile work is
blocked. A blocked renderer keeps the mobile rehearsal and TokenTock on hold.

## MR acceptance criteria

### MR 01 — Measure a realistic cold build

**Owner** — Docker fixtures and measurements under `deploy/docker/trial_builds/`.

- Keep the existing small rehearsal. Add separate, disposable probes for a
  modern Compose build, a watch package built with Zeus, and actual screen
  capture for each platform. Check SDK terms, offline operation, authentication
  requirements and Linux compatibility before committing to a renderer.
- Record downloaded and expanded bytes, package count, peak scratch space,
  cache use, runner and worker memory, wall time and first failing limit.
  Measure the build separately from the deliberate qualification OOM test.
  The [Compose file](../docker-compose.yml) caps the runner at 512 MiB.
  The worker has a separate memory limit and a 2 GiB workspace. Check the
  [plan limits](../viberr_executor/build_plan.py) of 768 MiB downloaded,
  1,200 MiB expanded and 512 packages, plus the 2 GiB cache. A larger
  memory allowance alone leaves those limits unchanged.
- **Pass** with reproducible measurements or a precise, demonstrated blocker
  for each probe. Record the smallest viable remedy. No privileged mode,
  host devices, silent license acceptance or change to production limits.
  A probe result alone never qualifies a renderer.

### MR 02 — Separate requirements from verified inputs

**Owner** — Proposal validation in `viberr_runner/automatic.py` and focused tests.

- Extend the existing proposal with bounded tool and package requests, version
  constraints, input paths, intended test entrypoints and expected outputs.
  Support multiple project roots, conflicting versions in separate roots and
  anticipated files on an empty base. Preserve accepted plans and old receipts.
- Keep the draft separate from the exact setup result. Only the trusted
  resolution path may issue a receipt. A request cannot grant a host,
  supply a trusted executable, change policy or remove a required check.
  Reuse the current versioned build plan for resolved data where it fits.
  Bind the receipt to the source, request, policy, worker boot and operation.
- **Pass** with a locked repository, a monorepo, an ambiguous version conflict,
  a plan-only base, forged receipts and unexpected dependency inputs. Existing
  frozen checks and follow-ups must still round-trip.

### MR 03 — Acquire packages without a release catalog

**Owner** — `viberr_executor/tool_resolution*.py`, `build_downloads.py` and
the setup grant in `viberr_runner/compact_connections.py`.

- Start with a generic archive or registry package from a permitted publisher.
  Ask for a package identity and version constraint. Use trusted metadata and
  existing lock integrity to obtain a concrete release, size and digest.
  Record why the artifact was trusted. Reject unverifiable or conflicting pins.
- Only the image-owned fetcher may use the scoped network grant. Bind requests
  to the approved registry, package path, phase and limits. Send no project
  files, credentials or logs to registries. Documentation approval grants no
  package access. Repository scripts and downloaded tools run offline.
- **Pass** when an unlisted package and a second release resolve against
  controlled publisher metadata with no code edits. Reject unsafe paths,
  unapproved origins, redirects, tampering, excessive downloads and partial
  responses. Preserve the existing verified pins as regression fixtures.

### MR 04 — Prepare an isolated, usable workspace

**Owner** — Shared worker integration in `compact_worker.py`, `build_plan.py`,
`build_packages.py`, `build_task.py` and `automatic_task.py` under `viberr_executor/`.

- Reuse existing setup and validation operations. Stage verified inputs,
  install tools under the task directory, set local paths and run version,
  launcher and minimal compile or test probes. Support normal project commands
  in disposable offline copies. Keep trusted verification tools read-only.
- Separate metadata lookup, offline resolution and package download. When a
  resolver needs additional metadata, return package identities to the
  trusted fetcher for validation. Bound the number of rounds, total bytes
  and time. Keep package managers, plugins and scripts off the network.
- Allow temporary manifests and lock generation in scratch for a first build.
  Return ordinary project locks and diagnostics to the builder for inclusion
  in the reviewable diff. Keep caches, SDKs, signing material and generated
  build artifacts outside the Git export.
- Use MR 01 measurements to address proven limits. Prefer staging in smaller
  batches. If a bound must change, update the matching runtime policy,
  Compose limits, audit and qualification together. Reject oversize work
  before filling the worker. Keep acquisition incremental on large inputs.
- **Pass** on a fresh worker with no preinstalled project toolchain. Verify
  cleanup after timeout, cancellation and disk exhaustion. A second project
  cannot read the first project's scratch files or modify its verified tools.

### MR 05 — Let the agent solve setup problems

**Owner** — `viberr_runner/factory_roles.py`, `factory_lifecycle.py`,
`automatic_setup.py` and `native_automatic.py`.

- Replace the catalog-driven intake prompt with discovery from the frozen
  repository. Run the MR 04 preparation step before accepting intake.
  On a missing dependency, feed bounded, redacted diagnostics back to the
  agent. Permit one revised proposal within the existing allowance. Stop on
  repeated failure, cancellation, changed authority or exhausted budget.
- Use the existing schedule, allowance and selected-account checks before
  each model action. Preserve the original deadline and journal operation
  identities. Never weaken tests during setup repair. Once accepted, keep
  the baseline fixed through builder repairs and independent verification.
- **Pass** the first milestone with an unfamiliar public CLI and two versions.
  Also prove a missing tool is resolved after one correction,
  an impossible request stops cleanly, and no operator pin entry is needed.
  Run the ordinary Automatic path with a controlled model and real tools.

### MR 06 — Resolve JavaScript projects and CLI tools

**Owner** — Extract the npm resolution in `viberr_runner/automatic.py` into
its own module. Own its worker-side resolution and fixtures. Coordinate
the extraction with 08 before either edits the same file.

- Use the package manager's normal resolution and lock format. Support
  transitive dependencies, integrity checks and the platform-specific
  packages actually required by the fixture. For an initial build, generate
  a normal lock from verified metadata and check it against the candidate.
  Run any required install hooks only in the offline sandbox.
- **Pass** a real Zeus watch build with JS tests and verified ZAB contents,
  plus an unrelated npm CLI using the same path. Exercise a changed lock,
  a bad integrity value and a missing dependency. Keep Zeus knowledge in
  the project fixture and platform checks.

### MR 07 — Resolve JVM and Android builds

**Owner** — JVM resolution and SDK staging under `viberr_executor/` and
separate Gradle fixtures. Use the shared acquisition step from 03.

- Respect wrapper and JDK requirements. Resolve plugins, transitives, SDK
  components, Kotlin, Compose and lint from permitted sources. Use the
  ecosystem's own resolver in scratch with staged metadata. Obtain additional
  missing artifacts only through MR 03. Keep project build logic offline.
- **Pass** a plain JVM project with executed tests and a modern Compose
  project with tests, lint and a verified debug APK. Change a dependency and
  verify the new resolution. Missing license approval, unavailable packages
  and invalid signatures must produce specific holds. No fixed version bundle
  or TokenTock branch in production code.

### MR 08 — Reuse verified inputs and recover safely

**Owner** — `viberr_executor/build_cache.py`, baseline reuse in
`viberr_runner/automatic.py`, worker health and `runner_control/automatic_recovery.py`.

- Reuse immutable verified blobs. Scope reusable decisions to project,
  repository, branch, input digests, target platform, policy and qualified
  tools. Recompute candidate inputs even if intake missed a lock. Keep
  anticipated first-build inputs local to their original attempt.
- A restart requires fresh setup proof. Reconcile pending operations before
  retrying. Retain the existing one-retry rule for a verified capability
  change. Routine polling, a reboot and quota reset cannot trigger paid loops.
- **Pass** cold and warm builds, two projects with conflicting versions,
  changed locks, damaged cache, revoked permission, lost acknowledgements
  and worker restart. No duplicate claim, model call or publication.

### MR 09 — Qualify mobile screen evidence

**Owner** — Worker capture and qualification, `viberr_runner/factory_visual.py`,
`platform_verification.py` and review evidence.

- Today's `require_platform_renderers` rejects every requested mobile surface.
  Replace that blanket decision only for platforms proven feasible in MR 01.
  Capture a real screen from the candidate using a compatible offline renderer.
  Bind each capture to platform, candidate, worker boot and operation.
- **Pass per platform** when the reviewer sees the correct DEMO screen and
  a changed screen produces different evidence. Reject stale or substituted
  captures, blank images, packaged screenshots and unrelated desktop windows.
  Require both proofs for a mixed change. If a platform cannot run safely,
  document the constraint and keep that path blocked. Hardware checks remain
  separate.

### MR 10 — Explain progress and actionable holds

**Owner** — `work_queue/readiness_presentation.py`, `work_queue/services.py`,
`runner_control/plan_presentation.py`, existing templates and browser tests.

- Keep **Automatic** as the project setting. Show one short Queue reason.
  Put selected versions, evidence, attempts, cache use and the next useful
  action in History. Reuse current states and controls. Classify the cause
  where the runner observes it. Keep retry eligibility in the existing
  claim checks so the UI cannot accidentally release a hold.
- **Pass** when a missing SDK or renderer shows **Waiting for environment**,
  an ambiguous product decision shows **Needs input**, and a dependency
  waits for a verified human merge. Prevent stale or duplicate retries.
  Verify redaction, keyboard access and desktop and phone screenshots.

### MR 11 — Prove a first build without preparing the answer

**Owner** — `deploy/docker/trial_builds/`, Docker checks, README and affected
architecture, operations, execution policy and recovery docs.

- Start with an empty cache, the pinned plan-only source and issue text.
  A controlled model may propose requirements and candidate files. It may
  not inject a build plan, artifact list, prepared cache or success receipt.
  Use real package resolution, offline tests, lint, APK, ZAB and both
  platform captures. Exercise an unrelated project on the same image.
- **Pass** when independent verification and fresh review see the exact
  candidate, one simulated PR is recorded, and issue 2 waits for a simulated
  human merge before building on the new base. Repeat with warm cache and
  changed inputs. Prove failed setup, skipped tests, substituted artifacts,
  missing screen evidence and lost responses cannot produce a false success
  or duplicate delivery. Report unsupported cases as blocked.

## Review and release

- Use `gpt-6.2-sol` at high effort for implementation, tests, mocks and fixes.
  Use xhigh for isolation, dependency integrity, recovery and evidence reviews.
  Assign a fresh Sol reviewer to each MR. Astra owns architecture decisions,
  cross-MR integration and final review of the complete diff and evidence.
- Follow [AGENTS.md](../AGENTS.md) and the [branch workflow](plan.md#how-to-deliver-each-mr).
  One owner per shared file. MR 04 defines the resolver interface shared by
  06 and 07. MR 05 owns shared lifecycle edits until it lands. Land any
  common registration edits sequentially. Rebase dependent work onto reviewed
  parents and rerun checks on the resulting tree. Update affected docs with
  each MR so partial releases have accurate instructions.
- Run focused Docker tests per MR, the applicable `boundary` or `operations`
  checks, and all required CI checks. Before release run the full suite with
  `bash test.sh`, then `bash deploy/docker/checks.sh trial-builds`
  and `bash deploy/docker/checks.sh trial-rehearsal`. Record exact commits,
  resource measurements, skips, screenshots and review decisions.

## Live trial

This plan authorizes no deployment, paid calls or GitHub activity. For a
separately approved rollout, drain, back up, verify a separate restore, deploy
once and qualify the new boot. Recheck the selected accounts, schedule, budgets,
documentation permissions and trial scope. Keep existing settings intact.

Retry [TokenTock #1](https://github.com/innateessence/TokenTock/issues/1)
only after the relevant checks pass. Verify Sol implementation, independent
Astra review and at most one open PR. Keep
[#2](https://github.com/innateessence/TokenTock/issues/2) waiting for a
verified human merge. Leave #3 onward excluded. Record any unresolved
hardware requirements in the PR. Viberr never merges or enables auto-merge.
