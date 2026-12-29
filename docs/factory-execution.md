# Factory execution contract

With factory review enabled, a suitable issue follows this sequence.

```text
Issue → Intake → Specification → Build → Trusted checks → Reviews → Decision
Decision → Private result
Decision → Authorized PR → Human merge
```

Intake and specification freeze scope, risk, acceptance criteria and affected
surfaces. Only the builder may modify candidate source. Code review always runs.
Trusted paths and intake surfaces add security and UX/UI reviewers. Missing
required role or browser capability stops dispatch. Review and decision sessions
each use the approved review connection with read-only source. Intake,
specification and build use the fixes connection. Role settings cannot change
the selected account, backend, executable, network policy or tool grants.

Automatic issue fixes run qualified read-only intake before creating a task
branch, with or without factory mode. Intake assesses whether the issue has a
clear, bounded fix and records the verdict in History. Accepted issues proceed
with the recorded criteria. A qualified intake profile is required for automatic
issue claims. When factory mode is off, intake uses the selected implementation
model and instructions. Run the model-free `compact_worker qualify-roles`
step after worker boundary qualification on each boot.

In the project's **Advanced settings**, operators can approve individual public
HTTPS pages. They can also approve an origin such as `https://docs.zepp.com/`
or a narrower path prefix such as `https://docs.zepp.com/docs/reference/`.
Intake for an initial GitHub issue fix can select links that already appear in
the imported description of a public GitHub issue and match those scopes.
Use a canonical HTTPS link with a plain path. Query strings, fragments, user
information, encoded paths and identifier-like paths are excluded from scoped
selection. Intake can select up to three entries by number from a list of at
most six. Individually approved pages take priority. The runner rejects copies
of approved URLs in the intake result before saving it.

The trusted runner fetches the exact selected pages anonymously before it
records accepted intake or creates a work branch. It verifies current approval
and, for scoped links, current public repository visibility and the frozen
issue description. It rejects known credential material and private network
destinations. It sends only the approved URL path and uses one bounded HTTPS
response without redirects. Scope entries start empty. Changing them revokes
the previous approval and a new queue attempt takes the new settings. A scope
authorizes links from the public issue description. Exact URLs support private
issues or pages absent from the issue. When an essential page is missing from
the list, intake asks for approval.
If a selected page is unavailable, History identifies the reference number and
the run stops before implementation. Restore access to that page and queue the
issue again.

The specification and builder receive the retrieved text as quoted task data.
Ordinary issue fixes supply it directly to the builder. Page instructions have
no authority over commands, credentials, network access, package downloads or
publication. The intake record holds the URL and the SHA-256 digests of the
response and extracted text. The private runner workspace holds the extracted
text and protected prompts for replay. The runner verifies text against the
receipt and checks frozen prompts against their digests. Missing or changed
private text requires reconciliation before another role starts. The runner
rejects direct repetition of the approved URL or of a complete page of at least
128 characters in the structured specification or build result. Reviewers
still assess source changes and model paraphrases. Progress reports for roles
that see approved references use fixed status messages. Triage, incoming PR
review, analysis and PR follow-up skip documentation consultation.
When a catalog is withheld, the runner can still finish reporting an already
published PR after confirming its existing delivery and termination records.
The app may acknowledge an owned record by digest when its contents are withheld.
The runner checks that digest against the original journaled payload.

Contexts, plans, role outputs, routing records and round decisions are immutable
and bound to the owning run, selected connections, configuration, specification,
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

Termination evidence for a batched run can include receipts for up to 45
worker operations. The `native_termination` artifact can additionally carry up
to 1,000 stopped local child records, including Git processes. Each child record
has a 256-byte canonical JSON limit and the list has a 256 KiB budget. The
remaining termination evidence and its API envelope use the existing 64 KiB
limit. Uploads above 64 KiB use the runner's standard JSON serialization or its
compact form so the endpoint can account for the list's exact wire size.

The runtime is the [four-container architecture](architecture.md). New projects
that fix issues require independent review by default and use this pipeline.
Existing factory settings continue to require the pipeline. Worker, account,
model, browser and release qualification each require their own evidence.
Engineering evidence is bound to the source, image and boot. Live acceptance
must also verify the selected providers.

Publication describes the accepted scope, the Git delta from the pinned base and
the named checks that passed for the exact committed candidate. It uses bounded
scope and verification choices from the existing intake. File paths, issue and
review prose, commands and logs stay private. The Git summary counts additions,
updates and removals. A rename contributes one removal and one addition.
Each Automatic check has its own row with evidence types and any verified JUnit
counts, including reported skips. Fixed profiles report their configured check
names. Individual test case counts and skips are unavailable for fixed profiles.
The description records earlier failed
validation attempts when present and states whether the pinned base has GitHub
Actions workflow files. A candidate workflow cannot supply a GitHub Actions pass
for its own delivery.

The PR links to the verified upstream issue number. `Fixes #N` requires the
default branch and a current factory decision that explicitly confirms the full
scope after independent review of the exact candidate against its final
specification. A passing fixed profile alone provides check-level evidence.
Remaining verification from intake or the final decision uses `Refs #N` and
names the needed browser, device, maintainer, external service or external CI
work. A base refresh carries forward the earlier generation's pending checks.
Incomplete confirmation from an earlier generation, reported skips, ordinary issue
fixes, older decisions that lack confirmation and non-default targets also use
`Refs #N`. Required worker checks and reviews must
pass before any publication regardless of the remaining human work. Manual tasks
without issue intake describe the tested change and checks using the same evidence.

When a project has a Fork URL, checkout still reads upstream and the task branch
is published to the configured fork. The selected publication credential must
read upstream, push to the fork and be authorized to open an upstream PR.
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

Monitored projects with Fix issues enabled can repair their own open, non-draft
PRs when GitHub Actions reports a current CI failure or a maintainer requests
changes in a formal review. Each current event can start one attempt. The
original and current repair allowances bound attempts for that PR, up to two.
The runner checks out the exact previously validated head from the repository
that owns the branch and treats review or CI details as untrusted task data.
The original source, validation profile and required reviews govern the repair.
CI feedback requires upstream Actions read permission and an explicit GitHub
association with the PR. GitHub can omit that association for fork workflows,
so the app skips those CI events. Formal maintainer reviews remain eligible
with the corresponding read permissions.

A repair has one builder invocation followed by independent checks and any
required reviews. Before publication the runner checks the PR, feedback and
permissions again. If eligible, it pushes one validated child commit under a
lease for the exact previous head, then reads the existing PR by number. An
uncertain push is reconciled through read-only observations of that branch and
PR. When the update is visible after cancellation, History preserves the
delivery evidence alongside the canceled outcome.
After three temporary transport failures, the runner waits at least 60 seconds or
until GitHub's later retry time before reading again. The wait survives runner
restarts. If the read credential is missing or revoked, the claim remains held
until authorized reads can resume or an operator reconciles the outcome.
If the task ref disappears or points to another commit before an uncertain
push can be verified, the runner retains the claim for operator reconciliation.

Humans merge every PR. A delivered PR releases the execution slot so eligible work
can continue during review. Projects default to one outstanding PR at a time.
Dependent work waits for verified human merge ancestry. Deployment follows its own
release process.

See [settings and routing](factory-routing.md), [native conformance](native-factory-conformance.md),
[Claude Code](native-claude-factory.md), [OpenCode](factory-opencode.md), and the
[read-only acceptance observer](factory-acceptance.md). The
[release contract](plan.md#release-acceptance) defines the evidence still needed for live use.
