# Runner credential boundary

Runner authentication is provisioned separately with `provision_runner`.
The queue's `VIBEARR_API_TOKEN` cannot retrieve selected secrets. The runner never
receives the application's encryption key or database credentials.

Supported credential selections are:

| Purpose | Provider and type |
| --- | --- |
| Issue imports, issue reads and repository publication | GitHub token, selected separately for each purpose |
| Codex and Claude Code | Runner-managed subscription login reference |
| OpenCode | External Ollama connection and installed model |

GitLab, SSH keys, model API keys and uploaded subscription-session JSON are not
supported credential types. Keep credential records and private state from before
the canonical Vibearr schema separate. For an existing canonical installation,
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

## Selected secret API

`POST /api/v1/runner/secrets/` requires runner Bearer authentication. Preflight
selects an account already present in the authenticated configuration and requires
a `RunnerPreflightGrant` for that runner and credential:

```json
{"scope":"preflight","backend":"codex","credential_id":1}
```

GitHub preflight also requires the selected `project_id`. It returns read-only
preflight authority for projects available for native coding. An active owned
run supplies its claim and a current selected purpose:

```json
{"scope":"run","run_id":"<uuid>","claim_token":"<uuid>","purpose":"implementation"}
```

Run purposes are `implementation`, `issue` and `repository`. Reconciliation uses
`scope: "reconciliation"` and permits only registered owned native work with an
issue or repository read purpose. Projects that permit native coding can
reconcile with the current version of the same selected credential. A project
that switches to private reviews only requires both a publication intent
registered while coding was authorized and the original credential version.
Selection changes, revocation, stale claims and foreign ownership fail closed.
There is no fallback to an import credential or another project's account.
Responses and errors are non-cacheable.

A subscription grant requires a verified same-account login. The trusted runner
uses the private account fingerprint to bind login use and allowance reads. The
grant includes IDs of past connections for the same subscription so the runner
can carry their drain safeguard into the account's journal entry. Configuration
and gate reports show local connection references and budget status. Removing
preflight permission blocks later allowance reads through the runner API.

A private PR review uses the model account preflight grant and an
`implementation` secret scoped to the active review claim. The app uses the
selected runner issue-read credential to fetch the pinned pull request from
GitHub. Review code and the runner receive the verified source bundle through
the review source endpoint. A review has no public `issue` or `repository`
secret grant, including during reconciliation. On a review-only project, the
GitHub preflight endpoint grants neither credential. PR discovery still uses
the independent import credential.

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
