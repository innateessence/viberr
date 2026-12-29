# Runner credential boundary

Runner authentication is provisioned separately with `provision_runner`.
The queue's `VIBERR_API_TOKEN` cannot retrieve selected secrets. The runner never
receives the application's encryption key or database credentials.

Supported credential selections are:

| Purpose | Provider and type |
| --- | --- |
| GitHub discovery, source reads and repository publication | GitHub tokens selected for each purpose |
| Codex and Claude Code | Runner-managed subscription login reference |
| OpenCode | External Ollama connection and installed model |

GitHub discovery uses the import connection in **Settings**. Source reads use the
selected Code Runner's **GitHub read credential** or its project runner override.
Publication uses the Code Runner's **Repository credential**. A saved GitHub
connection can serve all three roles across profiles and projects. Approvals for
source recipients and each GitHub write belong to the individual project. The
project's **Reserved GitHub credential** blocks use of that connection for
publication across all projects.
See [GitHub permissions](connections.md#github).

GitLab, SSH keys, model API keys and uploaded subscription-session JSON are not
supported credential types. Keep credential records and private state from before
the canonical Viberr schema separate. For an existing canonical installation,
take a quiesced backup that includes the stored credentials and encryption key
before upgrading.
See [drain, backup and upgrade](docker-operations.md#drain-backup-and-upgrade).

Use [Connections](connections.md) to add an account, run a free check and grant
preflight access to a provisioned runner.

Sign in, reconnect and log out through the
[Docker operations procedure](docker-operations.md#subscription-login). Managed
login files stay in the runner's private volume. The app stores the connection
and a verified account fingerprint. A selected agent receives only its own login in a
temporary home; supported refresh is collected after descendant termination.
Trusted control and Git credentials remain inaccessible to candidate code.
Saving a selection never proves live authentication, model access or readiness.

When upgrading, a single existing profile with an explicit runner assignment,
a valid source connection, and a verified subscription owner or an explicitly
configured Ollama connection can retain the project's authorization. A paused
project keeps its workflow choices. Projects without a clear assignment require
confirmation in Projects before they can execute. Saved review and issue posting
choices remain visible while access waits for confirmation. An attempt claimed
before the upgrade can report or reconcile its registered effects. Start a new
authorized claim for any further execution or publication.

Verify the selected Codex or Claude subscription in **Connections** before
confirming project access. First sign-in makes that connection eligible for a
new confirmation. Reconnecting the same verified account retains its saved
project approval. A disconnected, revoked or unverified subscription receives
no project work or idle usage queries.

## Selected secret API

`POST /api/v1/runner/secrets/` requires runner Bearer authentication. Preflight
selects an account for a permitted project workflow and requires a
`RunnerPreflightGrant` for that runner and credential. Observe projects confer
no model preflight access:

```json
{"scope":"preflight","backend":"codex","credential_id":1}
```

GitHub preflight also requires the selected `project_id`. It returns read-only
preflight authority for projects available for native coding. Exact task
preflight includes `item_id`, `profile_id`, `selection_revision` and
`manual_only` when applicable. Add `purpose: "review"` to retrieve the Review
PRs connection for an exact factory fix. Both connections require preflight
grants before a factory fix can be claimed.

An active owned run supplies its claim and a current selected purpose:

```json
{"scope":"run","run_id":"<uuid>","claim_token":"<uuid>","purpose":"implementation"}
```

Run purposes include `implementation`, `issue` and `repository`. A native fix
with `fix_review_routing: true` also permits `purpose: "review"` with a frozen
reviewer role or `decision` in `role`. That grant returns only the pinned review
account and uses `access_mode: "review-read-only"`. A role-scoped implementation
grant accepts intake, specification or build. A factory fix rechecks current
project approval, both runner preflight grants, and both pinned account selections
and versions before further dispatch. Explicit role model choices use the approved
connection for that role.
The app can check that a role belongs to its frozen purpose before preparing a
session, then verifies the session and candidate bindings when registering the
dispatch.

Reconciliation uses
`scope: "reconciliation"` and permits only registered owned native work with an
issue or repository read purpose. Reconciliation retains the original selected
credential reference. The trusted runner can read back an original registered
delivery with a rotated version of that reference when its project, selections,
destination, runner assignment and publication authorization remain pinned.
When one connection served both source reads and publication, its rotated
version can support either read-only reconciliation purpose. Actual withdrawal
of an approval or write permission fences the rotated material even if
permission is restored. New dispatch always needs the current approval.
Reconciliation requires the original verified upstream owner and holds while
GitHub discovery verifies a repository transfer.
Selection changes, revocation, stale claims and foreign ownership fail closed.
There is no fallback to an import credential or another project's account.
Responses and errors are non-cacheable.

A private fix requires the selected GitHub source-read credential for preflight,
issue refresh and upstream checkout, plus the approved implementation account
and, for factory review, the approved review account.
The `repository` purpose and publication reconciliation are unavailable to a
private fix even if the project later enables PR publication. While a private
fix owns the active slot, GitHub preflight is paused. The existing account
allowance checks and claim-scoped source reads remain available.

A subscription grant requires a verified same-account login. The trusted runner
uses the private account fingerprint to bind login use and allowance reads. The
grant includes IDs of past connections for the same subscription so the runner
can carry their drain safeguard into the account's journal entry. Configuration
and gate reports show local connection references and budget status. Removing
preflight permission blocks later allowance reads through the runner API.

A private PR review uses its resolved model account preflight grant and an
`implementation` secret scoped to the active review claim. The app uses the
selected runner issue-read credential to fetch the pinned pull request from
GitHub. Review code and the runner receive the verified source bundle through
the review source endpoint. A review has no public `issue` or `repository`
secret grant, including during reconciliation. On a review-only project, the
GitHub preflight endpoint grants neither credential. PR discovery uses the
connection selected in Settings.

For projects that opt in to [GitHub review feedback](runner-settings.md#optional-github-review-feedback),
the trusted runner obtains the pinned repository publication token through the
dedicated feedback endpoint after the private review completes. The feedback
endpoint checks the owned claim, completed result, current publication
authority and credential version. Immediately before the GitHub write, the app
must confirm that the same protected dispatch is still authorized. The worker
continues to receive the review input and selected model account only.

With **File verified issues on GitHub** enabled, the trusted runner can obtain
the pinned repository publication token through the dedicated analysis filing
endpoint after a successful private scan. The app checks the owned claim,
current project and credential, and the verified, non-sensitive finding.
The runner uses the token for upstream checks and the single issue submission.
The token stays out of the worker, run snapshot, ordinary secrets response,
journal and logs. [Optional GitHub issue filing](runner-settings.md#optional-github-issue-filing).

Issue and PR discovery can succeed independently. A GitHub token with access to
pull requests can keep reviews eligible when the issues endpoint is unavailable.
Both feeds wait when GitHub rate-limits the shared import credential.

Successful responses contain `schema_version: 1`,
`credential: {id, provider, kind, version}` and `material: {secret}`. OpenCode
connection material is a JSON string. Subscription material identifies the managed
login; it is not an uploaded provider session. Keep secret responses outside
prompts, command lines, saved plans, evidence and logs.

## Rotation, redaction and recovery

Editing a secret increments its version only when the encrypted payload changes.
Revocation permanently blocks further delivery from that row. Create and select
replacement credentials to restore access; stop existing processes and revoke
credentials at the provider when necessary. Already delivered material cannot be recalled.

Credential changes and claim snapshots share the settings/credential lock order.
Project and retained-run references prevent accidental deletion. Previous
ciphertexts remain in the private `CredentialSecretVersion` history so reporting
can redact an earlier version after rotation. They are never returned by the
secret endpoint or exposed through configuration and evidence.

Evidence, progress and finish errors redact selected credential values and their
retained versions. Missing encryption or invalid material fails reporting closed.
Completed retries compare the saved input digest without decrypting secrets again.
Back up the encryption key, ciphertexts and private login volumes together; use
[recovery](runner-recovery.md) to retire old authority after restore.
