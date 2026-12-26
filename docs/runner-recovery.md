# Runner recovery, cancellation and retention

The trusted runner keeps its journal in the private `runner-data` volume at
`/var/lib/viberr`. It persists controller/run/operation identities before external
effects and saves durable checkpoints around dispatch, validation and publication.
The app stores scoped run history and immutable public evidence separately.

A lost response is uncertainty, not permission to repeat work. Reconcile the
original operation UUID, worker instance/boot, manifest and protected receipt.
Unknown or unconfirmed execution retains its fence. Terminal success needs actual
confirmed descendant termination and verified export bytes; disappearance alone
does not establish a successful result.

Pause/resume operates on the same task without extending its frozen deadline.
Cancellation requires confirmed cleanup. Controller or worker restart preserves
the original run and cumulative charges. A worker restart invalidates its
boot-bound qualifications. Requalify the new worker boot before further dispatch.
Resolve the original attempt before requesting another invocation.

After a worker restart, the runner keeps read-only status available and checks
the original setup or agent operation for termination on the same worker
instance. The original egress grant expires with that boot. A verified
termination releases setup and other connections without a subscription login
to return. For a subscription, the runner also needs a recorded return digest
that matches the persisted login. The connection fence blocks new claims
until that evidence is available, even if the new boot passes qualification.

Use the readiness reason and operation UUID to inspect the original attempt.
If a worker was replaced, keep processing paused and recover the original
worker state under the maintenance procedure below. A new instance cannot
prove termination of the original operation, even when it uses the same image.
For a missing subscription return, preserve the original runner and worker
records and reconcile the return against the same selected account. If the
original state or return cannot be verified, leave processing paused and
escalate to the operator responsible for recovery. Keep the journal and login
lease intact. Once the runner confirms settlement, qualify the current worker
boot before resuming.

Delivery intents retain exact repository, base, candidate commit, verified branch
and PR identities. Reconcile an ambiguous GitHub response by those identities
before publishing again. A delivered PR does not mean it was merged or deployed.
Human review releases the worker slot, while dependent work waits for trusted
merge evidence and exact ancestry.

Open an owned attempt from **Activity** or **History** to inspect its evidence
or request cancellation. Wait for termination confirmation. Pause the selected
profile from **Code Runners** to hold new claims and pause work at its next safe
checkpoint. The controller reconciles interrupted work from its journal and
the protected worker and GitHub records. Use the [maintenance drain](docker-operations.md#drain-backup-and-upgrade)
when taking the stack down.
Removed credentials remain revoked; retained private history is available only
for ownership/recovery and redaction checks.

Retention separates source/exports from private logs. Purge only acknowledged,
terminal resources belonging to the expected run. Active, unknown, unconfirmed
and wrong-run work remains protected. Tombstones retain original identities and
digests so a replay cannot restart removed work. Do not blanket-prune images,
volumes or unrelated installations.

The runner also compacts its private connection journal in batches of up to
100 records. It asks the app which runs have acknowledged terminal reporting
before removing full records. Setup and agent records become eligible
independently once finished and bound to an acknowledged run. Older records
without a saved run binding need matching termination evidence from the
original worker. Pending and unresolved records, auth probes without an app
run, and records whose ownership or acknowledgement remains uncertain still
count toward the 1,000-record limit.

Connection cleanup continues at that limit and keeps the existing login lease
in place. New connection operations wait for capacity. Existing operations can
still finish and return their login. The private health report includes the
record, finished and unresolved totals, the limit, counts from the last batch,
the latest observation and last confirmed removal times, and distinct reasons
for capacity and connection recovery. A missing timestamp means the runner has
yet to report that observation. An old observation may describe earlier state.

Keep the private `connections/retired` directory with the runner volume. Each
receipt binds the original operation and worker scope to the run, completion
digest and any login return digest. The runner writes the receipt durably
before removing the full record. A restart can retry a partial batch, and an
old operation ID cannot receive another grant. Preserve both the journal and
receipts during recovery. If capacity stays blocked after maintenance cycles,
check the reported reason, reconcile the original evidence, and confirm the app
acknowledged reporting before retrying.

Drain before upgrading or taking a quiescent backup. Restore only into empty
volumes in a separate Docker project, retaining the snapshot's own recipe and
credentials. Restore disables processing and replaces controller/worker authority;
old tokens and reports never establish the restored installation's readiness.
See [Docker operations](docker-operations.md) for the supported commands and
[release acceptance](plan.md#release-acceptance) for current proof requirements.
