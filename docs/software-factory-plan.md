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

Publication uses the tested commit and a fixed PR description. The PR targets the
upstream repository and an issue fix includes `Fixes #N` for the verified upstream
issue. When a project has a Fork URL, checkout still reads upstream and the task
branch is published to the configured fork. The selected publication credential
must read upstream, push to the fork and be authorized to open an upstream PR.
Before each push or PR creation, the supervisor checks the owned publication
intent, current source, competing work, the upstream open PR limit, the repository
identities and the task branch. If the provider response is lost, it uses the frozen
publication identity to look up the original ref or PR.

Git and GitHub address publication by repository and branch names. A namespace
change or branch update can race the final identity and ref checks. The
supervisor verifies the updated ref and repository after a fork push, and the
returned identities, head and publication marker after PR creation. It retains
the original claim if it cannot verify the outcome. A retry uses the existing
publication journal.
An unconfirmed outcome can require operator reconciliation if the selected read
credential has been revoked.

Humans merge every PR. A delivered PR releases the execution slot so eligible work
can continue during review. Projects default to one outstanding PR at a time.
Dependent work waits for verified human merge ancestry. Deployment follows its own
release process.

See [settings and routing](factory-routing.md), [native conformance](native-factory-conformance.md),
[Claude Code](native-claude-factory.md), [OpenCode](factory-opencode.md), and the
[read-only acceptance observer](factory-acceptance.md). The
[release contract](vibearr-mvp.md) defines the evidence still needed for live use.
