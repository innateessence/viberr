# Automatic development environments

**Replacement plan · A1–A6**

A project owner selects **Automatic**. The agent figures out how to build and
test the project from its repository and the task. Viberr gives it a disposable
workspace, controls what it can access and verifies what actually ran.

**An unfamiliar language or build tool must require zero changes to Viberr.**
That includes the worker image, prompts, application code, settings and trusted
verification code. The owner supplies no Viberr recipe, custom lockfile, tool
list or checksums. A new project can start with only a description and an issue.
The worker still has real limits. A task that needs a different OS, a license,
more resources or an unapproved download waits with that specific reason.

This supersedes the [original eleven MRs](https://github.com/innateessence/viberr/blob/f981e7585af3/docs/automatic-environments-plan.md).
The new series starts after #266–#271. Leave #272 unmerged. Retain the
isolation, resource and evidence safeguards from the earlier work.

## What happens on a real task

1. **Inspect.** The read-only agent reads the pinned source, project instructions,
   CI, issue and existing tests. It decides which tools, versions, directories,
   setup commands, checks and outputs matter. For a new project it makes
   reasonable choices consistent with the issue. Ask the owner only when a
   product decision cannot be inferred.
2. **Try it.** The agent requests public inputs and proposes ordinary commands.
   The worker obtains permitted inputs, then runs the commands without credentials
   or network access in fresh scratch space. The agent sees bounded, redacted
   diagnostics and can adjust setup within the existing repair budget.
3. **Freeze the checks.** The runner records the working setup, verified
   inputs and mandatory checks before editing. Preserve requirements from the
   issue, base and existing policy. For a first build, prove the tools work now
   and record which files and tests the candidate must supply. Never report
   missing tests as a successful first build.
4. **Build and verify.** The builder edits source and requests checks through the
   worker. For each candidate, reconstruct the environment against its exact
   tree. An independent run starts clean and repeats the required checks on the
   same commit. Review sees that commit, the changes to tests and build inputs,
   and the actual results. Publication still requires all existing gates.
5. **Discard.** Destroy writable state and terminate descendants on every exit.
   Reuse verified downloads where authorized. A different project can choose
   completely different tools on the same worker.

For example, a repository might document a custom command in a subdirectory.
The agent can read its help, obtain the required release, try the command,
discover a missing dependency and rerun it. If the next commit changes the
command or its inputs, the agent reassesses the change. Viberr never needs to
recognize that command, directory name or file format.

## Where the decisions belong

| Decision | Owner |
| --- | --- |
| Which files matter, how to install dependencies, how to invoke the build and interpret failures | The agent, using the project and its own tools |
| Which public sources are permitted, which credentials can be used and what resources are available | Existing operator policy and scoped runner grants |
| What bytes arrived, which processes ran, what they produced and whether they stopped | The trusted worker, independently of model answers |
| Which obligations remain mandatory, whether a retry is allowed and whether publication is safe | The runner and existing review and delivery gates |
| Approving new trust, accepting licenses and merging PRs | A human |

**No ecosystem logic in production project automation.** No language detection,
tool IDs, release catalogs, filename tables, package manager adapters, dependency
parsers, launcher rules, per-stack prompts, preinstalled project SDKs or fallback
recipes. Moving the same rules into configuration, plugins or fixtures used at
runtime fails this requirement. Viberr's own implementation dependencies and
isolated test projects cannot become a source of project defaults.

Keep the four services, one worker slot, shared queue, existing journal, cache,
schedule, budget and repair controls. Use the current operation and receipt
formats where possible. No extra container per project, persistent build service,
workflow language or setup editor.

## How an unfamiliar tool gets installed

- **Use the existing split between acquisition and execution.** The agent can
  propose downloads and ordinary command arguments, a working directory and
  expected outputs. The worker computes identities and records results. The
  agent cannot issue receipts, grant network access or choose a privileged
  profile. Installation is local to the disposable workspace. Keep the model
  session separate from all execution of project or downloaded code.
- **Fetch data only.** Only the trusted downloader has a short-lived grant.
  Permit bounded public reads under approved origins and paths. Bind each
  request to authorized public input, such as a release reference backed by
  approved public metadata. Validate each additional reference independently.
  Deny arbitrary outbound URLs, private addresses, redirects outside policy,
  uploads, project contents, credentials and logs. A repository string or
  failure message alone cannot authorize a request. Keep trust policy separate
  from tool selection. An additional source needs explicit authorization.
- **Let project tools handle their own formats.** Stage verified archives,
  metadata and dependencies read-only. The agent can run the project's tools
  offline to plan installation, extract inputs, create a local dependency
  store or generate ordinary lockfiles. If more inputs are needed, return
  requests to the same downloader and repeat within one deadline and cumulative
  byte, storage and operation limits. No network for package managers, hooks,
  scripts or test processes. No model call per dependency. A temporary helper
  written by the agent may translate project tool output into a batch of
  input requests. Run it offline as untrusted code, bind its bytes to the
  attempt and discard it afterward. Never install it as a Viberr plugin.
- **Verify provenance.** Check independent integrity evidence from an authorized
  source or an existing trusted pin before use. Record exact bytes, digests and
  provenance for replay. A digest invented by the agent or calculated only
  after download cannot establish trust. If safe acquisition cannot be proved,
  hold the task with the missing prerequisite. Never add a special resolver to
  make a demonstration pass.
- **Keep checks independent.** Freeze required checks and their evidence before
  the builder can modify them. Protect the verifier and its inputs from setup
  and candidate code. Use worker-observed execution, fresh outputs and
  independently verifiable evidence such as executed test counts or a
  runner-controlled behavioral check with known expected results. Treat a
  generated report as untrusted. An exit code, model assertion, copied artifact
  or candidate-written success file alone never proves a pass. Hold when no
  trustworthy evidence is available. Existing platform and visual requirements
  stay mandatory.

## Delivery by MR

Each row has one implementation owner. A1 defines the shared contract. A2 and
A3 can then proceed in parallel. **Prove the first unfamiliar project in A4
before spending time on reuse or UI polish.** Integrate from the actual reviewed
`main` at resumption. Do not stack on the abandoned feature branches.

| MR | Branch | Needs | Deliverable |
| --- | --- | --- | --- |
| A1 | `feature/project-setup-contract` | — | Establish a tool-independent request, evidence boundary and failing examples |
| A2 | `feature/isolated-project-setup` | A1 | Acquire verified inputs and run arbitrary project setup offline |
| A3 | `feature/agent-project-discovery` | A1 | Let the agent discover, try and correct setup |
| A4 | `feature/verify-project-checks` | A2, A3 | Prove an unfamiliar build and replace the old production path |
| A5 | `feature/replay-project-setup` | A4 | Safely reuse bytes and recover without duplicate work |
| A6 | `feature/rehearse-automatic-projects` | A4, A5 | Explain holds and rehearse the full operator workflow |

### A1 — Define the smallest useful request

**Owner** — Runner and worker request validation, shared test fixtures.

- Trace the current intake, setup, verification and follow-up paths. List every
  place a tool name, filename or version changes behavior, including defaults,
  permissions, error classification and prompts. Assign worker rules to A2,
  agent instructions to A3 and final routing and retirement to A4.
- Reuse source bindings, command arguments, paths, resource limits and output
  expectations. Separate untrusted proposals from trusted observations. Keep
  immutable historical evidence readable. Old plans cannot establish fresh
  authority for a new execution.
- **Pass** when requests with previously unseen names, multiple roots, paths
  with spaces and anticipated files round-trip without selecting a tool type.
  Reject escaping paths, forged success, changed policy and substituted inputs.
  Capture the old failure on an unfamiliar project as a regression case.

### A2 — Make setup a general sandbox capability

**Owner** — `viberr_executor/`, acquisition grants in
`viberr_runner/compact_connections.py` and Docker boundary tests.

- Reuse the downloader, task UID, isolated slot and private cache. Replace
  tool-specific acquisition and launcher probes with the same operations
  for every request. Keep authorization per source, never per language. Implement
  bounded acquisition and offline setup as described above. Support batched
  requests, tool-generated dependency resolution and an ordinary generated
  lockfile handed to the builder for review. No root install or host access.
- **Pass** on a cold worker with an unfamiliar tool and a transitive dependency
  discovered during setup. Prove that bootstrap, hooks and tests cannot reach
  the network, secrets, control API or another project's files. Exercise
  tampering, disallowed destinations, oversized extraction, cancellation,
  timeout, disk exhaustion and cleanup. Run Docker boundary qualification.

### A3 — Let the agent drive discovery and correction

**Owner** — `viberr_runner/factory_roles.py`, `automatic_setup.py`, lifecycle
and correction handling. Use A1's contract with a controlled worker in tests.

- Remove catalogs and tool instructions from the prompt. Provide project
  context and the sandbox capabilities. Let the agent choose how to inspect,
  prepare and probe the environment. Support conflicting versions in separate
  directories and a plan-only base.
- Return verified failure diagnostics for one bounded setup correction under
  the current repair allowance. Preserve the original checks and deadline.
  Recheck the account, schedule, reserves, drain, pause and cancellation
  before each model action. Missing permission or integrity is a hold.
- **Pass** when an omitted input is discovered and repaired, a repeated
  failure stops, and a revoked grant, exhausted allowance or lost response
  cannot trigger another paid action. Check that no prompt supplies the answer.

### A4 — Prove the change and remove the old path

**Owner** — Runner, worker and controller verification, integration tests and
removal of the superseded code.

- Connect A2 and A3 to ordinary Automatic fixes, repairs and follow-ups. Run
  setup against every exact candidate. Derive change detection from the whole
  source tree initially. Reconcile changed requirements without relaxing
  frozen checks. Require fresh independent verification and review.
- Remove remaining project-specific dispatch, version tables, special probes and
  dependency readers from the execution path, including the merged work in
  [#271](https://github.com/innateessence/viberr/pull/271). Remove dead code,
  bundled project locks and obsolete runtime documentation. Retain safeguards
  and regression tests. Keep prior records readable and reconcile in-flight
  work before switching. Never silently convert existing explicit check
  selections to weaker checks. Audit other project workflows for hidden
  language defaults and prevent fallback to them. Where a saved selection
  cannot be honored, retain its history and explain the hold. Test an upgrade
  with populated data and rollback using the matching images and backup.
- **Pass** the Docker portion of the [unfamiliar project test](#unfamiliar-project-test)
  on the integrated worker. Also reject an empty or all-skipped suite, a changed
  verifier, an omitted mandatory test, forged output, a stale receipt and a
  different commit presented for publication. Stop the rollout on any failure.

### A5 — Reuse downloads and recover safely

**Owner** — Worker cache, runner journal and controller recovery.

- Start with verified, immutable downloads only. Recheck integrity and current
  authorization on each use. Recreate writable directories and setup proof
  for every run. Avoid caching agent decisions until correctness is demonstrated.
- **Pass** cold and warm runs, a changed dependency with an unfamiliar filename,
  two projects requiring different versions, corrupted bytes, revoked access
  and restart. Reconcile original operation IDs after lost acknowledgements.
  Preserve one retry only for a verified capability change. Polling, reboot
  and quota reset alone cannot repeat a model call, claim, push or PR.

### A6 — Explain outcomes and rehearse delivery

**Owner** — Queue, History, browser acceptance, Docker rehearsals and operator docs.
UI work can start beside A5 once A4 passes.

- Keep **Automatic** as the only setup choice needed. Show the short reason in
  Queue and the observed steps, checks, reuse, redacted failure and next action
  in History. Distinguish an environment hold, a product question and a dependency
  waiting on a verified human merge. Reuse existing retry controls.
- **Pass** with a disposable plan-only repository. Fix the first issue, verify
  and review the exact candidate, simulate publication once and keep the next
  issue blocked until the simulated merge is verified in Git. Drop responses
  at claim, model start, push, PR creation and completion. Verify no duplicates.
  Check desktop, phone, keyboard access and redaction. Update README, architecture,
  execution policy, setup, recovery and operations docs.

## Unfamiliar project test

1. Build the worker once. Record its image digest, policy and empty cache.
   An independent reviewer then selects an unfamiliar real project and a
   second one using a different language and build system within the same
   authorized limits. Neither toolchain may be preinstalled. Include a
   nonstandard entrypoint and a transitive dependency.
2. Give intake the unmodified repository and issue. No Viberr-specific files,
   prepared environment, injected plan, hidden fixture branches, operator pins
   or per-project image. Run real installation, build and tests. Repeat with
   changed inputs and show the new resolution. Break a test and confirm that
   delivery stops. Run both projects on that same image.
3. Keep the evidence honest. Controlled model responses can test the machinery
   in Docker. They cannot prove that an agent discovered an unfamiliar setup.
   Record that claim as **unverified** until a separately authorized live blind
   trial succeeds without coaching. Report any blocker in terms of the missing
   capability or authority. A missing language adapter fails the design.

## Review and release

Use [AGENTS.md](../AGENTS.md) and the [MR workflow](plan.md#how-to-deliver-each-mr).
Use isolated GPT-6.2 Sol owners and
fresh independent Sol reviewers. Use high reasoning by default and xhigh for
isolation, integrity and recovery. Astra reviews the complete diff, removal of
special cases, evidence and residual limits before accepting each MR.

Run focused Docker tests and applicable `boundary` or `operations` checks per
MR. Require green CI on the reviewed head. Before release run `bash test.sh`,
the disposable `trial-builds` and `trial-rehearsal` checks, and verify rollback
with a separate restore. Keep engineering checks, live acceptance and deployment
as separate decisions. No automatic merges.

## Live trial

Publishing the reviewed Viberr changes and deploying the application leave
live provider calls paused. Preserve settings and the maintenance drain.
TokenTock stays held.
A general setup pass cannot substitute for approved SDK access, qualified
platform evidence or hardware. A future authorized trial stays scoped to
issues #1 and #2, with #2 waiting for a verified human merge. Leave #3 onward
excluded. Viberr never merges PRs or enables auto-merge.
