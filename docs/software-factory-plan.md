# Factory execution contract

The current pipeline is:

```text
Issue → Intake → Specification → Build → Trusted checks → Reviews → Decision → PR → Human merge
```

Intake and specification freeze scope, risk, acceptance criteria and affected
surfaces. Only the builder may modify candidate source. Code review always runs;
trusted paths and intake surfaces add security and UX/UI reviewers. Missing
required role or browser capability stops dispatch. Role settings cannot change
the selected account, backend, executable, network policy or tool grants.

Automatic issue fixes run qualified read-only intake before creating a task
branch, with or without factory mode. Intake assesses whether the issue has a
clear, bounded fix and records the verdict in History. Accepted issues proceed
with the recorded criteria. A qualified intake profile is required for automatic
issue claims. When factory mode is off, intake uses the selected implementation
model and instructions. Run the model-free `compact_worker qualify-roles`
step after worker boundary qualification on each boot.

Contexts, plans, role outputs, routing records and round decisions are immutable
and bound to the owning run, selected connection, configuration, specification,
candidate and protected worker identity. A model's narrative, `passed` boolean or
PR URL cannot replace trusted execution, validation or delivery evidence.

Checks and reviews apply to one exact candidate. Repairs share the minimum of the
execution-policy allowance, frozen factory allowance and hard maximum of two.
An explicit zero allows no repairs. A changed candidate requires fresh validation
and routed reviews. An exhausted or canceled run cannot publish a change.

Native adapters retain the prepare/start/inspect/events/outcome/cancel/reconcile
contract. Unknown execution retains its fence; lost responses never authorize a
replacement invocation. Worker termination, source exports, complete bounded
transcripts and usage evidence remain distinct authorities.

The runtime is the [four-container architecture](architecture.md). Factory mode
is disabled by default. Enabling a setting does not establish a qualified worker,
account, model, browser or release. Engineering evidence is source/image/boot
bound and cannot substitute for live selected-provider acceptance.

Publication uses the tested commit and a fixed PR description. An issue fix
includes `Fixes #N` for the verified issue in the same repository. Before each
push or PR creation, the supervisor rechecks the owned publication intent, source,
competing work, the project's open PR limit, and the repository and branch through
the current publication credential. If the provider response is lost, it looks up
the original operation and reports the verified ref or PR.

GitHub creates a PR by branch name. Another repository actor can advance that
branch between the final ref read and creation. The supervisor verifies the
returned head and publication marker, and retains the original claim if it
cannot verify the outcome. A retry uses the existing publication journal.
An unconfirmed outcome can require operator reconciliation if the selected read
credential has been revoked.

Humans merge every PR. Automatic merging and deployment remain disabled until a
separate explicit rollout. A delivered PR releases the execution slot so eligible
work can continue while a human reviews it. Projects default to one outstanding PR
at a time. Dependent work waits for verified human merge ancestry.

See [settings and routing](factory-routing.md), [native conformance](native-factory-conformance.md),
[Claude Code](native-claude-factory.md), [OpenCode](factory-opencode.md), and the
[read-only acceptance observer](factory-acceptance.md). The
[release contract](vibearr-mvp.md) defines the evidence still needed for live use.
