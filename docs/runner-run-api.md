# Runner control API

The queue HTTP API and machine control API use separate bearer credentials.
`VIBEARR_API_TOKEN` is the generic queue token. A provisioned runner identity uses
its dedicated token; it cannot authenticate generic queue calls, and the generic
token cannot claim owned runner work or retrieve execution credentials.

`POST /api/v1/items/` still enqueues manual submissions.
`POST /api/v1/items/claim/` returns HTTP 410. Configure a managed runner, assign
its identity to a profile and confirm project access in Projects, then use
`POST /api/v1/runner/runs/claim/` with the runner token, controller proof and
current configuration revision. Use `manual_only: true` and the selected
project IDs for manual-only claims. Existing legacy tokens can finish their
original items through `/api/v1/items/<id>/finish/`.

All machine paths begin `/api/v1/runner/`. GET identity/configuration/readback
calls are observations; they cannot claim or start work. Claims, controller
binding, immutable artifacts, native dispatch/status, delivery and completion
have their own authenticated POST contracts and idempotency identities.

| Path family | Responsibility |
| --- | --- |
| `identity/`, `configuration/` | Scoped identity, capabilities, frozen configuration inputs |
| `runs/claim/`, `runs/active/`, `runs/<UUID>/` | Claim intent, current ownership and reconciliation |
| `runs/<UUID>/claim/` | Recover an existing owned claim token |
| `runs/<UUID>/progress/`, `artifacts/`, `evidence/` | Versioned progress and immutable evidence |
| `runs/<UUID>/review/source/` | Read the pinned PR source or recheck its current eligibility |
| `runs/<UUID>/analysis/filing/` | Authorize or reconcile issue filing after a verified private scan |
| `runs/<UUID>/finish/` | Complete the owned attempt with its verified result |

Machine configuration includes projects with a current approval for the caller's
profile. Candidates require an enabled workflow and mode. Multiple approved
profiles can run private workflows with distinct model accounts. GitHub writes
require a single approved publication connection across the project.

Persist a run UUID before claiming. Repeating that UUID returns its original
attempt or empty observation; it never selects new work. Use a new UUID for a new
poll. Only claim/recovery responses expose the active claim token. Ordinary
readbacks omit tokens, digests and secret payloads. The server enforces one active
owned task and rejects foreign, stale or conflicting writes.
Project mode and approved profile/account/source pins are checked on claim and
again at protected dispatch. The claim also pins whether that attempt can
publish. A later grant does not authorize previously private work.

Ownership is bound to a private controller secret and durable local journal.
Immutable contexts, plans, native operations and factory artifacts retain their
original run/configuration/candidate identities. A plan is task data, not authority
to change tools or permissions. New source needs new trusted validation/review
evidence before native delivery can be marked ready.

Native success requires protected actual execution/termination receipts, current
source/export checks, registered worker profiles and qualified roles. PR
delivery requires verified Git/PR evidence. Client-supplied summaries,
public/redacted display documents or agent-created URLs cannot grant success.
Read complete paginated artifacts and
original authenticated worker statuses for recovery, rather than treating a
truncated inline history as complete evidence.

## Private fixes

New coding snapshots pin `fix_intent` to `private` or `publish`. Private projects
and Contribute projects without PR permission pin private intent. The active
claim can use the selected GitHub source-read and implementation grants.
It has no publication grant, fork checkout or publication operation. Later
permission changes cannot change the recorded intent.

After intake, implementation, trusted checks and any required reviews, the
supervisor builds a preview between the frozen base and the final inspected
commit. It posts one `native_private_fix` artifact under the UUIDv5 derived
from the run UUID and the name `native_private_fix`. The version 1 payload
binds `context_id`, `context_digest`, `workspace_id` and the latest passing
`validation_id`. The artifact accepts a UTF-8 `diff` of up to 16 KiB with
`diff_status: "available"`. Binary, oversized, unsafe or unavailable
previews use an empty diff and an omission status. The app withholds previews
that contain known or recognizable credentials. Machine readbacks omit the
preview body. Document retention removes this artifact after acknowledged
completion.

Send `status: "succeeded"` and `outcome: "fixed_privately"` to `finish/` with
the active claim token and an empty result URL. The app verifies current
authority, the saved candidate and checks, and confirmed resource termination
before releasing the slot. Exact completion replays remain idempotent after
the preview expires. A private completion has no publication receipt.
An active private retry keeps the original claim until the supervisor reports
termination, including when a checkout is still in progress.

## Private pull request reviews

Request native candidates with `include_reviews=true`. A native claim can
provide both explicit `project_ids` and `review_project_ids` arrays. Pass an
empty coding array when only reviews are ready. Replaying a review claim UUID
requires that its project appear in `review_project_ids`. If the original
selection is unavailable, use the claim recovery path with the same controller
proof.

The review source endpoint takes the active `claim_token` and `mode` of
`bundle` or `check`. Bundle requests also supply the qualified
`reviewer-code` role profile. The server reads GitHub with the selected
issue-read credential and verifies the pinned upstream, base and head. A
successful bundle response includes `eligible: true`, `bundle` and
`source_digest`; a successful check returns `eligible: true`. The
`review_input` evidence stores the digest, qualified profile and validated
line anchors with their diff sides. Right-side anchors refer to the pinned
head. Left-side anchors refer to the PR preimage. The bundle itself stays
outside app storage.

Bundles support up to eight UTF-8 text files, with limits of 96 KiB per source
blob, 128 KiB per patch, and 768 KiB for the canonical bundle. The app checks
the open, non-draft PR and its pinned commits, repository identities, owners
and refs before and after bundle collection. It reads the current Git blobs
and the former versions at the comparison merge base through the upstream
repository. Missing patches, incomplete diffs, binary files and recognizable
credentials in reviewed source return an ineligible result. The immutable
comparison's raw diff must identify all changed files as regular files with
unchanged modes. Symbolic links, submodules and file mode changes are ineligible.

GitHub collection checks an 11-second deadline between requests and between
streamed body reads. Socket inactivity timeouts are at most three seconds and
shrink as the deadline approaches. A peer that sends HTTP headers or chunk
framing slowly can keep a urllib operation busy past the app deadline. The
runner's separate 15-second request deadline limits how long it waits.

Register one `native_intent` for the fixed read-only review prompt, using the
run UUID and the source digest as the context identity. Intent registration
checks saved source, qualification and current claim authority. The runner
uses the live source check immediately before dispatch. A successful
`native_agent` records the worker's unchanged export and `report_digest`,
the SHA-256 digest of the validated report in canonical JSON. Confirm resource
termination with `native_termination`. Coding contexts, plans, factory
artifacts, publication and generic evidence writes are unavailable on review
claims.

To complete a successful review, post to `finish/` with `claim_token`,
`status: "succeeded"`, `outcome: "reviewed"`, empty `result_url` and
`error_summary`, and a `review_report` object. Its `findings` array
contains up to ten findings, each with a changed-file `path`, integer
`line`, `impact`, `evidence` and boolean `sensitive` flag. An empty array
records a completed review with no findings. The app rechecks live source,
current authority and worker termination. It saves the report with completion
only when it matches the reviewer result digest. A provider read failure returns
503. An authority, revision or report digest conflict returns 409.

After completion, the same claim and result, including the report, replay
without a new GitHub read. Failed and canceled reviews finish without a report.
Cancellation requires confirmed termination. The completed report, validated
line anchors and pinned PR identity remain available after retention removes
local source and logs.

## GitHub issue filing after project analysis

The app pins filing authority in the configuration snapshot only for new
analysis claims that opt in. The `filing` selection binds the project version,
publication credential ID and version, and whether the scan uses the
repository's default branch. The analysis identity still pins the original
repository, owner, branch, commit and day. The worker receives no publication
grant. The publication credential must be separate from all import and
issue-read selections across projects and runner defaults. The app checks
both credential IDs and token material, including retained versions of the
selected read credentials.

The filing endpoint is a POST from the trusted runner with the original
`claim_token`, the successful `finish_digest` and an `action`. It responds with
`status: "done"` when the attempt cannot proceed or has finished. A `prepare`
response of `"ready"` includes the upstream repository, analysis identity,
publication token, issue document digest, finding fingerprint and the
path, function and exception used for matching. A previously dispatched
attempt can receive `"reconcile"` with its original GitHub actor ID in place
of match data. The endpoint releases the selected token only for this
exchange, and the trusted runner keeps it in memory.

Pass the issue digest and authenticated GitHub actor ID to `dispatch`.
An approved dispatch returns `status: "send"` with the issue title and body
once. The runner rechecks GitHub state, then uses `confirm` with the same
digest and actor ID immediately before submission. The app rechecks current
authority and returns `status: "confirmed"` when the protected dispatch is
still valid. `result` records a fixed outcome. For `posted`, include the
positive `issue_number` verified against the expected GitHub repository and
the authenticated publication actor. The app retains protected dispatch and
result receipts for History. If two transient requests to record the result
fail, the controller keeps the completed claim and leaves reporting
unacknowledged. It checks again on later cycles until reporting succeeds or
the 15-minute window after completion closes. Recovery after a committed
dispatch uses a bounded, read-only lookup for the exact marker, title and
body and the original authenticated actor. It permits no further GitHub write.

Token rotation/revocation does not stop external work or release its fence.
Reconcile and confirm original termination before changing ownership or retrying.
See [credentials](runner-credentials.md), [settings](runner-settings.md),
[recovery](runner-recovery.md) and [factory acceptance](factory-acceptance.md).
