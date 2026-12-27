# Native execution policy

Viberr dispatches only into a registered, authenticated, qualified
`compact-worker-v1` runtime. The app controls frozen configuration, ownership and
grants; the trusted runner controls native dispatch and publication; the worker
enforces the task boundary. Host execution and runtime Docker-daemon control are
unsupported.

Trusted project configuration selects an installed validation recipe, native provider,
account/model, registered profiles, permitted network hosts, time/token/repair
budgets, resource limits and delivery behavior. Task content cannot change these
permissions. Unknown capabilities/versions, arbitrary host paths, wildcard/private
network escapes and invalid limits are rejected.

Routine setup, context retrieval, editing and validation need no per-command or
plan approval inside that policy. Immutable specifications and role JSON describe
work; they do not grant capabilities. Only builder profiles permit source changes.
Intake, specification, review and decision profiles are read-only. Visual reviews
also require qualified browser execution and current source-bound captures.

Private pull request reviews use the qualified `reviewer-code` role with a fixed
prompt and one immutable `review.json` file. The worker checks the review context
and the exact archive before starting the selected model. It passes the JSON as
data over standard input and starts the model CLI in an empty working directory
with command execution, subagents, file tools, browser tools and connectors
disabled. The worker's model-free role qualification checks this launch recipe
on the current boot.

The pinned Codex CLI checks `shell_tool` before registering shell handlers. The
worker disables that gate and code mode. Codex still reports `unified_exec` as
enabled because it selects the engine behind the shell-tool gate.
[Pinned Codex shell tool registration](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/core/src/tools/spec_plan.rs#L1222-L1254).

Keep live private reviews disabled until the selected provider, account and
model pass acceptance on that worker. Use complete synthetic review bundles
with expected findings near both ends of the input. Check both a small bundle
and one near the 768 KiB archive content limit. Confirm that the provider sees
both findings and fails explicitly when its context cannot hold the complete
input. The archive limit bounds transport bytes. Models and provider settings
determine how much of that input fits their context.

Private project analysis uses the same isolated `reviewer-code` role with a
fixed analysis prompt and a pinned `analysis.json` sample over standard input.
Analysis dispatch requires the dedicated `private_analysis_no_execution`
check in the worker's current boot proof. A review proof from the current boot
that omits this check can still qualify private pull request review. For a
supported crash, the worker can run a separate, offline Python 3.12 standard-library
check. Its installed calculator reads the pinned expression as data and applies
fixed operations to the control and failure inputs. The application source stays
inert throughout both steps.

Keep live project analysis disabled until the selected provider, account and
model pass acceptance on that worker. When live acceptance is authorized, use
a small synthetic sample and one near the 896 KiB canonical JSON limit, both
within the raw file bounds. Place the cited calculation near the end of the
larger input to check that the provider received the complete sample. Confirm
that the installed check succeeds on the control input and reproduces the exact
failure twice at the pinned calculation. With **File verified issues on
GitHub** off, confirm that each scan records private results in Viberr and
leaves GitHub issues, reviews and refs unchanged. Qualify optional filing
separately on a designated test repository. The trusted runner handles filing
after a successful scan, using its selected publication credential. The worker
keeps the same read-only analysis role and offline verification check.

The effective repair allowance is bounded by both frozen execution and factory
policy and never exceeds two. Explicit zero remains zero. Retries and resumes
retain original deadlines, usage charges and operation identities. Unsupported
quota information cannot authorize further work.

The trusted worker validates fresh candidate snapshots.
Dependency artifacts are run-bound, and protected tool changes cannot replace
the checks that evaluate them. Publication requires the complete current factory
chain, original terminal receipts and exact source/export verification.

Choose **Checks** in Projects. **Automatic** opts fixes into a build plan based on
the pinned base. The worker can fetch tools and dependencies only from its
approved package sources during setup. Changed or newly discovered dependency
inputs require an exact lock resolution and verified artifact pins. The npm v3
adapter supports exact direct registry packages. The worker
runs verification offline against the exact candidate and requires evidence for
the frozen checks. Open the attempt in **History** for check results and setup
blockers, including unavailable pins and unsupported dependency inputs. Ambiguous
requirements need operator input. Project analysis requires **Python 3.12 unittest**.

**Viberr** runs the eight checks for this repository,
including the disposable PostgreSQL checks. **Python 3.12 unittest** runs the
project's `tests/test*.py` suite with the repository root and `src/` on the import
path. It requires a suite that runs on the Python standard library. Tests that
fail, cannot be imported, are absent, or are all skipped block publication.
The worker runs this recipe offline without credentials, a database, or dependency
installation. A project without a supported recipe can still be monitored.

Use PR delivery. Every PR requires a human merge, and automatic deployment remains
disabled. Configuration changes do not qualify a worker, provider or account.
See [architecture](architecture.md), [factory routing](factory-routing.md),
[native conformance](native-factory-conformance.md), and [release acceptance](plan.md#release-acceptance).
