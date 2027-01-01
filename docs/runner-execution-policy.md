# Native execution policy

Viberr dispatches only into a registered, authenticated, qualified
`compact-worker-v1` runtime. The app controls frozen configuration, ownership and
grants. The trusted runner controls native dispatch and publication. The worker
enforces the task boundary. Host execution and runtime Docker-daemon control are
unsupported.

Trusted project configuration selects checks, native provider, account and model,
registered profiles, authorized network destinations, time and repair budgets,
resource limits and delivery behavior. Task content cannot change these
permissions. The runner rejects unknown capabilities or versions, arbitrary host
paths, wildcard or private network access and invalid limits.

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

Choose **Automatic** under **Checks** for issue fixes. Intake chooses tools,
setup and required checks from the pinned project and issue. Only the trusted
downloader receives an acquisition grant, limited to approved public origins
and paths. Each input requires verified publisher evidence and current
authorization, including a cached download. Setup and checks run offline,
separate from the private model session and its credentials. See
[environment preparation](environment-preparation.md).

The runner freezes required checks and verifier inputs before edits. The
worker binds each pass to the exact candidate and records fresh, independently
verifiable results. Exit codes or agent assertions alone cannot establish
success. Work waits when required evidence, permission, platform support or
resources are missing. Read the reason in Queue and open the attempt in History
for observed results and the next action.

Explicit fixed check selections retain their existing policy and history.
If the installed worker cannot honor a saved selection, the work stays held.
Project analysis has a separate eligibility rule and a narrowly scoped
verification path. See [private project analysis](runner-settings.md#private-project-analysis).

Every PR requires a human merge. Publication and deployment require their own
authority. Configuration changes do not qualify a worker, provider or account.
See [architecture](architecture.md), [factory routing](factory-routing.md),
[native conformance](native-factory-conformance.md), and [release acceptance](plan.md#release-acceptance).
