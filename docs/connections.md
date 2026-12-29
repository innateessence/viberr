# Connections

Open **Connections** on your trusted LAN to add a named GitHub token, Codex or
Claude Code subscription reference, or external Ollama server. Each saved
connection keeps its credential ID. Saving, editing and testing a connection
leaves runner execution settings and project permissions in place.

## GitHub

Choose **GitHub** in **Add connection** and paste a token scoped to the intended
repositories. Use **Settings** for the GitHub API credential and **Code Runners**
for the **GitHub read credential** and the publication **Repository credential**.
Select the same saved connection wherever its GitHub permissions cover the
selected purpose. Publication is blocked if another connection selected for
reads contains the same token.
**Used by** links to settings that select the connection.
In **Projects**, review the resolved connection for each role and confirm
the allowed runners and each GitHub write for that project. If a publication
connection takes on its first discovery or source-read role, confirm access
again in each affected project before GitHub writes resume.

For a fine-grained personal access token, include the listed repository
permissions for the work you enable. GitHub includes **Metadata** read access.

| Purpose | Repository permissions |
| --- | --- |
| Discover issues and PRs | **Issues** read for issues, **Pull requests** read for PRs |
| Discover scheduled analysis | **Contents** read to resolve the base branch |
| Read source for execution | **Contents**, **Issues** and **Pull requests** read as needed for the selected workflow, including upstream PR refs |
| Follow up after a GitHub Actions failure on a private repository | **Actions** read on the repository whose workflow runs Viberr reads |
| Open and maintain Viberr pull requests | **Pull requests** write upstream, **Contents** write where Viberr pushes the task branch, and read access to upstream source and issue metadata |
| Post review comments | **Pull requests** write on the upstream PR repository |
| File verified analysis issues | **Issues** write and **Contents** read on the upstream repository for filing, duplicate checks and base-branch verification |

The publication account must have upstream push access to file issues.
For fork delivery, the selected publication connection must cover both the
upstream PR and the fork push. Fine-grained tokens are scoped to a single
resource owner and cannot contribute to public repositories outside that
owner. A fork and upstream under different owners may require a classic PAT
with a scope that covers both repositories, subject to their organization
rules. GitHub may also require organization approval or SSO authorization.
Grant only the GitHub permissions you plan to use. To keep a connection out
of publication, set it as the **Reserved GitHub credential** in a project's
**Advanced settings**. That reservation applies across projects. To clear an
existing reservation, open the connection's **Used by** list, follow each
reserving project link, and clear **Reserved GitHub credential** in **Advanced
settings**. Save the project and review publication access for each project
that needs to use the connection for writes.
[GitHub token permissions](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens),
[GitHub token limitations](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens),
[fork publication](github-work-selection.md#fork-publication).

Use **Test connection** for an account read. To check repository access,
choose a saved project repository or fork, then
test. The check reports metadata access and any classic repository scope it
can identify. It can report token rejection, organization SSO restrictions
and rate limiting. Use **Manage GitHub tokens** to review fine-grained token
repository selections and permissions. A successful metadata read still
leaves code, issue, pull request and write permissions unverified.

## Codex and Claude Code

Save a subscription reference, open **Manage**, and choose **Connect**. Keep
Viberr open while you authorize the connection in the provider tab.

- For Codex, enter the displayed device code in ChatGPT and then choose
  **Check sign-in** in Viberr. The ChatGPT account or workspace may require
  you to enable device authorization.
- For Claude Code, paste the full one-time authorization code from the provider
  page into the sign-in form. It includes the text after `#`.

Sign-in expires after five minutes. Use **Cancel sign-in** to abandon it, or
open **Manage** again in the same browser to resume it. Finish or drain active
coding work before changing a login. Sign-in is available while processing is
paused or disabled.

**Reconnect** refreshes a login for the same account. A failed or cancelled
reconnect keeps the previous login. Save a separate connection to use
another account. If the runner cannot identify a legacy subscription login, it
preserves the previous login and requires a separate connection for a verified
replacement.

Viberr keeps one active connection per verified provider subscription. A
duplicate sign-in points to the existing connection. Renewing that connection
preserves its token budget and weekly reset history. An account awaiting
verification may hold processing until you check its stored login or reconnect.

Under **Subscription budget**, select a reusable policy or **No token budget**,
then choose **Save budget selection**. Use **Edit selected budget** to change its
reserves and weekly drain. If an upgrade found conflicting assignments, the
connection holds processing until you explicitly save a selection here. See
[Token Budgets](runner-settings.md#token-budgets).

**Disconnect** blocks the subscription in Viberr immediately and requests
cancellation and egress revocation for active work using it. Requests already
sent to the provider and data already sent through a TLS connection cannot
be recalled. If work still holds the login lease or the runner is unavailable,
the app retries cleanup when it returns. Disconnect and deletion do not
sign out other devices or change the account at the provider.

**Test connection** checks the runner's stored login without starting a model.
Use the provider usage link to inspect your allowance. Model readiness and
worker qualification are verified separately. The operation grants no project
access or runner preflight permission. See [Docker recovery](docker-operations.md#subscription-login)
if browser sign-in is unavailable.

See the browser flow with fixture data on
[Codex desktop](screenshots/shared-06/codex-device-desktop.png),
[Codex mobile](screenshots/shared-06/codex-device-mobile.png),
[Claude Code desktop](screenshots/shared-06/claude-code-desktop.png) and
[Claude Code mobile](screenshots/shared-06/claude-code-mobile.png).

## Ollama through OpenCode

Save your external Ollama HTTP(S) origin, for example
`http://ollama.example:11434`. Use a server reachable from the Docker app
network. The check requests only the installed model list. It uses a single
read of `/api/tags`, refuses redirects and blocks loopback, metadata and
connected Docker network destinations. The app never exposes the saved origin
or sends inference requests in this check.

After a successful check, open **Code Runners**, select **OpenCode** and the
same connection, then pick an installed model. Tested model suggestions are
available in the same browser for ten minutes and expire when the connection
changes. You can enter a model ID explicitly. Model selections take effect
when you save the profile. Runner access to the server and worker readiness
are checked separately.

## Runner access

Under **Runner preflight**, explicitly grant access to the provisioned runner.
If several runners are available, choose the intended identity. A grant only
permits that machine to request this credential through the existing authenticated
preflight API when its configuration selects the matching account and purpose.
The runner still needs its own token and controller proof. An app connection
check grants no runner access. See [Runner credential boundary](runner-credentials.md).

Remove preflight access for a particular runner or revoke the connection to
block future secret retrieval from that credential. Create a replacement
connection after revoking. Already running processes may have material from a
prior retrieval. Use **Health** to inspect machine and worker readiness.
Subscription usage reads require this preflight grant. Removing it makes the
configured usage budget unavailable for that connection, including future
budget checks on a run already in progress.

See the synthetic [Connections list](screenshots/shared-07/connections-desktop.png),
[Ollama model list](screenshots/shared-05/ollama-models-desktop.png) and
[subscription budget on a phone](screenshots/shared-07/connection-budget-mobile.png).
