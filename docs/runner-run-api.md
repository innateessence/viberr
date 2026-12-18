# Runner control API

The queue HTTP API and machine control API use separate bearer credentials.
`VIBEARR_API_TOKEN` is the generic queue token. A provisioned runner identity uses
its dedicated token; it cannot authenticate generic queue calls, and the generic
token cannot claim owned runner work or retrieve execution credentials.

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
| `runs/<UUID>/finish/` | Complete the owned attempt with its verified result |

Persist a run UUID before claiming. Repeating that UUID returns its original
attempt or empty observation; it never selects new work. Use a new UUID for a new
poll. Only claim/recovery responses expose the active claim token. Ordinary
readbacks omit tokens, digests and secret payloads. The server enforces one active
owned task and rejects foreign, stale or conflicting writes.

Ownership is bound to a private controller secret and durable local journal.
Immutable contexts, plans, native operations and factory artifacts retain their
original run/configuration/candidate identities. A plan is task data, not authority
to change tools or permissions. New source needs new trusted validation/review
evidence before native delivery can be marked ready.

Native success requires protected actual execution/termination receipts, current
source/export checks, registered worker profiles and qualified roles. Coding
delivery requires verified Git/PR evidence. Client-supplied summaries,
public/redacted display documents or agent-created URLs cannot grant success.
Read complete paginated artifacts and
original authenticated worker statuses for recovery, rather than treating a
truncated inline history as complete evidence.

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

Token rotation/revocation does not stop external work or release its fence.
Reconcile and confirm original termination before changing ownership or retrying.
See [credentials](runner-credentials.md), [settings](runner-settings.md),
[recovery](runner-recovery.md) and [factory acceptance](factory-acceptance.md).
