# Runner control API

The queue HTTP API and machine control API use separate bearer credentials.
`VIBERR_API_TOKEN` is the generic queue token. A provisioned runner identity uses
its dedicated token; it cannot authenticate generic queue calls, and the generic
token cannot claim owned runner work or retrieve execution credentials.

`POST /api/v1/items/` still enqueues manual submissions.
`POST /api/v1/items/claim/` returns HTTP 410. Enroll the Docker supervisor,
enable a Code Runner profile and confirm project access in Projects. Use
the machine routes to request candidates and claim a specific item with the
runner token and controller proof. Existing legacy claim tokens can finish
their original items through `/api/v1/items/<id>/finish/`.

All machine paths begin `/api/v1/runner/`. GET identity/configuration/readback
calls are observations; they cannot claim or start work. Claims, controller
binding, immutable artifacts, native dispatch/status, delivery and completion
have their own authenticated POST contracts and idempotency identities.

| Path family | Responsibility |
| --- | --- |
| `identity/`, `configuration/` | Scoped identity, capabilities, frozen configuration inputs |
| `candidates/` | Exact queued items and profile turn orders |
| `gates/`, `gates/report/` | Read and report processing eligibility and subscription limits |
| `runs/claim/`, `runs/active/`, `runs/<UUID>/` | Claim intent, current ownership and reconciliation |
| `runs/<UUID>/claim/` | Recover an existing owned claim token |
| `runs/<UUID>/progress/`, `runs/<UUID>/artifacts/`, `runs/<UUID>/evidence/` | Versioned progress and immutable evidence |
| `runs/<UUID>/review/source/` | Read the pinned PR source or recheck its current eligibility |
| `runs/<UUID>/feedback/` | Authorize or reconcile an eligible review comment |
| `runs/<UUID>/analysis/source/` | Read the pinned base-branch analysis sample |
| `runs/<UUID>/analysis/filing/` | Authorize or reconcile issue filing after a verified private scan |
| `runs/<UUID>/finish/` | Complete the owned attempt with its verified result |

## Selection and claim

`GET configuration/` returns schema version 5, a shared `revision` and an ordered
`profiles` list. Each entry contains its stable `runner_configuration_id`, its
own `revision`, schema version 2, controls, approved project configurations and
selected credential metadata. Each project's `effective` object resolves
`implementation`, `review` and `analysis` separately with `_backend`, `_model`
and `_credential_id` fields. A disabled or unapproved route has empty backend
and model strings and a null credential ID. Check `native_dispatch_available`,
`review_dispatch_available` or `analysis_dispatch_available` for the selected
workflow. Profile revisions include applicable preflight grants, so
revoking one invalidates earlier selections. Shared account and credential
inventories are deduplicated. A profile’s subscription account includes a
`token_budget` with independent `weekly` and `five_hour` objects. Each object
contains `reserve` (a percentage or null) and `drains` (pairs of minutes before
reset and target percentages in time order). A drain becomes eligible at its
threshold, and the eligible stage closest to reset sets the target.
A null reserve has a 0% target. The supervisor still requires fresh provider
readings and a balance above each applicable target. Use each profile’s budget
for its selected account because different profiles can share an account.
An identity with no assigned profiles receives an empty list.

Configurations that fit in the response limit arrive in one JSON object. Larger
configurations arrive as `{revision, offset, size, chunk}` envelopes, starting at
offset zero. Each Base64 chunk contains bytes of the compact, key-sorted JSON
document with the top-level revision omitted. For each continuation, send
`revision=<revision>&offset=<bytes received>`. The app checks the current scoped
revision on every request and returns HTTP 409 if it changed. The supervisor
verifies offsets, total size and the assembled revision before using configuration.
Each response is bounded to 1 MiB. Clients can request a smaller bound with
`limit` (at least 256 bytes) and must carry it across continuations. The supervisor
bounds reconstruction to 16 MiB of decoded JSON and uses one request deadline
across all pages.

`GET candidates/` returns schema version 2 and the `configuration_revision` and
`selection_revision` for the current ordered queue. Each entry in `items`
contains `item_id`, `project_id`, `workflow` (`native`, `review` or `analysis`),
`profile_ids` in ordinary turn order, and `drain_profile_ids` in drain turn
order. The latter contains only profiles with a relevant subscription that
supports a configured drain. The trusted supervisor applies the current schedule,
qualification, account and usage checks before selecting a profile. For the same
item, an eligible draining account takes precedence. Set `manual_only=true`
to limit issue fixes to manual submissions. Approved reviews and analysis retain
their own eligibility checks.

Pages use `after=<next_after>` when `next_after` is non-null. The selection
revision covers all pages and must stay the same while traversing them. When it
changes, fetch the first page again. A candidate page contains IDs and workflow
metadata. Claiming is what retrieves the selected item's pinned source.

Persist a run UUID before sending `POST runs/claim/` with `run_id`,
`configuration_revision`, `selection_revision`, `item_id`, `profile_id`,
`drain`, and `manual_only` when using that selector. The app rechecks the
specific selection, project permissions, pause and revisions inside the claim
transaction. The claim pins the profile, account, model, credential versions,
source and publication authority. It updates the matching turn cursor once.
Confirm a changed route account or Ollama endpoint before it can receive project
source. When an operator changes saved project approvals, the project's access
version can fence owned work. Availability and reserves for an unrelated
connection do not change the current task's account authority.
Incoming reviews and analysis freeze only their own model route and GitHub
reader. Their frozen route uses the snapshot's `implementation_*` fields.
A fix that uses factory review requires approved implementation and Review PRs
routes and preflight grants for both connections. The Review PRs row supplies
the review account even when project PR discovery is off. New factory fix
snapshots set `fix_review_routing: true`, retain both effective routes and pin
both credential versions. Their `effective.factory.roles` gives each role's
resolved model and instructions. Intake, specification and build use the
implementation connection. Reviewers and decision use the review connection
with read-only sessions. A same-connection setup still uses separate sessions.
Previously claimed factory fixes retain their original account binding.
Turning off a project's independent review requirement applies to later claims.
The owned attempt keeps its review gates and can refresh allowance for its pinned
review connection while both preflight grants and project approvals remain valid.
The app keeps one active slot across all profiles, including frozen or unknown
operations. A rejected claim leaves the turn unchanged.

Repeating a committed UUID returns its original attempt, even after later
configuration edits. If an uncertain claim has no committed attempt and should
be closed, send `run_id` with `settle_empty: true`. It returns the committed
attempt if one exists or seals the UUID empty without choosing new work. Use a
new UUID for the next claim. Only claim and recovery responses return the active
claim token. Ordinary readbacks omit claim tokens and credentials.

Exact task preflight uses `item_id`, `profile_id`, `selection_revision` and
`manual_only` when applicable, in addition to the existing credential grant
fields. The grant must already permit the account selected for that exact task.
For a factory fix's review connection, add `purpose: "review"` to the exact
preflight request. Either required connection can make a factory fix eligible
for the drain turn if it meets the current drain conditions.
GitHub preflight also checks the approved coding project's exact source or
publication selection. The account-only grant supports connection status and allowance
reads. The supervisor rechecks task eligibility before any paid preflight.

Ownership is bound to a private controller secret and durable local journal.
Immutable contexts, plans, native operations and factory artifacts retain their
original run/configuration/candidate identities. A plan is task data, not authority
to change tools or permissions. New source needs new trusted validation/review
evidence before native delivery can be marked ready.

If a saved profile becomes invalid during a run, its existing registered
operations can still submit their exact delivery and termination evidence. Once
termination is verified, the supervisor can report a failed or canceled result
and release the slot. Starting work and issuing run credentials still require
current profile authority. A malformed schedule does not prevent read-only
GitHub reconciliation of existing work when its repository, owner, credential
and policy checks still pass.

Native success requires protected actual execution/termination receipts, current
source/export checks, registered worker profiles and qualified roles. PR
delivery requires verified Git/PR evidence. Client-supplied summaries,
public/redacted display documents or agent-created URLs cannot grant success.
Read complete paginated artifacts and
original authenticated worker statuses for recovery, rather than treating a
truncated inline history as complete evidence.

## Processing reports

`POST gates/report/` records a checkpoint and its profile configuration
revision. A current subscription reading can include `window_limits` keyed by
`weekly` or `five_hour`. Each entry gives `target_percent`, `drain_active`,
`next_change_at` and a timestamp or null in `suppressed_until`. Suppression restores
that window’s usual reserve after the authenticated account allowance increases
during a drain. The runner shares the observation and refill history across
profiles using that account.

`GET gates/` returns the latest checkpoint and retained profile readings.
Use the observation times, reported reset times and configuration revision
when presenting a current target or balance. These reports are observations.
The supervisor checks its current schedule, authority and fresh usage before
starting a prompt.

## Retention

`GET /api/v1/runner/retention/` returns schema version 1 with `workspaces` and
`logs` lists of eligible run IDs. Each list contains at most 100 IDs.
`POST` also purges eligible server-side documents and logs in bounded batches.
Only acknowledged terminal runs are eligible. Each run uses its pinned profile's
current retention periods, or valid periods saved with the run if its profile
has been deleted. Legacy runs with unresolved profiles remain protected.
`policy` contains the single resolved legacy profile's periods in days when
available and is otherwise empty. Use the run ID lists to decide what to remove.

Report local cleanup to `runs/<UUID>/retention/workspace/` with `resource`
set to `workspace` or `logs` and `status` set to `removed` or `missing`.
The server rechecks the run's ownership, reporting acknowledgement and the
applicable retention period before recording the result.

## Private fixes

New coding snapshots pin `fix_intent` to `private` or `publish`. Private projects
and Contribute projects without PR permission pin private intent. The active
claim can use the selected GitHub source-read and implementation grants and
the role-scoped review grant when factory review is required.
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

The candidates route includes eligible reviews with workflow `review`. Claim
their exact item and profile through the shared selection contract. Recover a
committed review claim through its original UUID and controller proof.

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
