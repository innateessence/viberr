# Connections

Open **Connections** on your trusted LAN to add a named GitHub token, Codex or
Claude Code subscription reference, or external Ollama server. Each saved
connection keeps its credential ID. Saving, editing and testing a connection
leaves runner execution settings and project permissions in place.

## GitHub

Add a GitHub connection with a token intended for one purpose. Use **Settings**
for issue discovery, **Projects** for a project's discovery override and
**Code Runners** for repository reads or authorized publication. **Used by**
links to saved settings that select the connection.

Use **Test connection** for an account read. To check repository access,
choose a saved project repository or fork, then
test. The check reports metadata access and any classic repository scope it
can identify. It can report token rejection, organization SSO restrictions
and rate limiting. Use **Manage GitHub tokens** to review fine-grained token
repository selections and permissions. A successful metadata read still
leaves code, issue, pull request and write permissions unverified.

## Codex and Claude Code

Save a subscription reference and open **Subscription setup in Docker**.
Its commands use your connection ID. The login command opens the provider
authorization flow. The status command checks the stored login in the private
runner volume while coding work is stopped. See
[Docker subscription login](docker-operations.md#subscription-login).

The connection check reads the encrypted reference in the app. Open the
provider usage link to review your account allowance. Actual runner login,
account identity, usage and model access remain unverified by this check.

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

![Connections on desktop](screenshots/shared-05/connections-desktop.png)
![Connections on mobile](screenshots/shared-05/connections-mobile.png)
![Installed Ollama models on desktop](screenshots/shared-05/ollama-models-desktop.png)
![Installed Ollama models on mobile](screenshots/shared-05/ollama-models-mobile.png)
