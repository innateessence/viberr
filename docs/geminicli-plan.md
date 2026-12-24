# GeminiCLI for Google AI Plus

**Integration plan · 23 December 2026.** Use the owner's personal Google AI
Plus account to run Gemini tasks within its included weekly allowance. The first
live milestone is one private incoming PR review with a result in History.
Keep existing profiles unchanged and ordinary processing disabled during
acceptance.

The offline groundwork pins Antigravity CLI 1.6.3, checks its signed-out
diagnostics in Docker, and exercises the weekly allowance parser, reserve gates
and private review contract with fixtures. GeminiCLI remains unavailable for
connections and native execution. The live steps below require a supported
account identifier and isolated login handoff, a verified weekly model mapping,
and containment proof on the selected worker boot.

## Product decision

Use **GeminiCLI** everywhere in Vibearr's UI. Use `geminicli` as the proposed
provider ID, `login` as the credential kind and Google's unmodified Antigravity
CLI (`agy`) as the internal executable. Ship one Google backend. Google
[ended consumer Google sign-in for Gemini CLI](https://developers.google.com/gemini-code-assist/docs/deprecations/code-assist-individuals)
on June 18, 2026.

[Google's plan comparison](https://antigravity.google/docs/plans/) groups Plus
with free accounts for Antigravity. Both get a weekly allowance. Google currently
lists Gemini Helium and Hydrogen for this tier. The subscription price gives no
guarantee of extra coding capacity or a fixed task count. Discover actual access
on the selected account. Stop when the included allowance runs out.

[Google's terms](https://antigravity.google/terms/) permit invoking the official
CLI headlessly. Give it one complete task per invocation. Keep authentication,
refresh and provider requests inside that CLI. Exclude direct use of Google
tokens, private API calls, raw inference proxies and pooling personal access
across users. Surface Google's data-use settings before approving private source.

## What the operator sees

1. In **Connections**, save a **GeminiCLI** subscription and choose
   **Manage → Connect**. Sign in with the personal Google account.
2. Grant the enrolled runner preflight access. Use **Test connection** to check
   the saved login and list available Gemini models without a model prompt.
   Optionally choose a weekly reserve.
3. Create a disabled **Code Runner** with **Review PRs** set to GeminiCLI and
   one available Gemini model. Leave fixes and analysis off for this trial.
   In **Projects**, confirm that connection for one **Private** test repository.
   Keep GitHub posting off. Use the existing GitHub source-read connection.
4. Check the remaining allowance, last reading and reset time in **Activity**.
   After qualification, run the designated review. **History** shows the pinned
   model, connection and private findings. **Activity** explains a quota hold,
   for example, “GeminiCLI has reached its weekly reserve. Next reset Friday
   at 9 AM.” Show a reset only when Google reports one.

## Implementation order

### 1. Prove the CLI fits the four-container runtime

Start with disposable Docker images and synthetic fixtures. Keep the
[four existing services](architecture.md). Run account checks only with
separate authorization. Keep CI free of provider logins and model calls.

| Question | Evidence required before enabling the provider |
| --- | --- |
| Can the images run it? | Pin one official Linux release and verify archive checksums for x86-64 and ARM64 in [install_agents.py](../deploy/docker/install_agents.py). Copy it into the runner and worker [image stages](../Dockerfile). Check version, help and required flags offline. Disable updates and shared or remote sessions. |
| Can a selected login survive restart? | Exercise [headless sign-in](https://antigravity.google/docs/install/?tab=cli) with `agy login --no-browser` and `agy login --status`. Google documents a [Linux keyring and D-Bus dependency](https://antigravity.google/docs/cli/troubleshooting/). Prove isolated, CLI-owned storage, restart, handoff to a clean worker home, renewal and logout without host services or shared home mounts. |
| Can we verify the same account? | Identify a stable account identifier from a supported CLI interface. Prove it survives refresh and changes on account switch. A successful status exit alone cannot bind a subscription. |
| Can we measure the allowance? | Capture redacted `agy models` and [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage/) output. Verify which model IDs share the Plus weekly limit, its units and reset format. Verify that these checks make no inference requests. |
| Can we contain the process? | Prove the CLI honors the scoped proxy, accepts inert input and can disable tools for private work. Check login, quota and model traffic separately against [Google's network guidance](https://antigravity.google/docs/business/networking/). Allow only required hosts per operation. |

If a supported login handoff, identity, quota or isolation check fails, record
the blocker and leave GeminiCLI unavailable. Never substitute an API key, enable
credit overages, import a personal browser profile or relax worker isolation.
See [login qualification](geminicli-login-qualification.md) for the offline
Docker check and the account evidence still required.

### 2. Connect one verified subscription

- Extend [credential choices](../credentials/models.py), forms, subscription
  authority and the [browser login flow](../credentials/browser_login.py).
  Bind the short-lived challenge to the browser session, connection version,
  enrolled runner and execution lease. Validate the Google authorization URL
  and callback. Keep codes, identity details and CLI state out of logs, browser
  history and saved reports. Commit a staged login only after the app approves
  its fingerprint.
- Extend [managed login](../vibearr_executor/managed_login.py) and
  [runner mediation](../vibearr_runner/compact_connections.py) for the storage
  proven in step 1. Existing bounded JSON file handling may need a separate
  storage adapter. Keep durable state in the private runner login volume. Pass
  only the selected opaque CLI state to a disposable task. Accept renewal only
  after confirmed termination and same-account verification. Serialize refresh
  with usage checks. Preserve duplicate, reconnect, disconnect and revoke rules.
- Extend [connection checks](../credentials/connection_views.py) with a runner
  request scoped to the operator's explicit check. Return only validated model
  IDs and login status. Expire suggestions on session, connection or account
  change. Keep scheduled usage reads behind the [project and preflight grants](runner-credentials.md).
- Use an explicit **GeminiCLI** display label in forms, access approvals, status,
  diagnostics and recovery instructions. Replace title-casing for this provider.
  Keep the executable name out of user-facing messages. Include migrations for
  credential and runner choices. Grant no project access on upgrade.

### 3. Enforce the Plus allowance before spending it

- Register the backend in [usage adapters](../vibearr_runner/backend_registry.py)
  and the runner's private usage path. Invoke the CLI with a deadline, bounded
  output and a current grant. The existing [HTTP usage readers](../vibearr_runner/subscription_usage.py)
  use provider tokens directly and must stay specific to their current providers.
- For the first release, support one verified weekly Gemini allowance shared
  across profiles using that subscription. Accept a remaining percentage or
  derive it from counts only with a known total. Block ambiguous model groups,
  unexpected limits, stale readings, missing resets and exhausted quota. After a
  reset, require a fresh reading. Token counts from a task cannot establish quota.
- Make required windows provider-specific in [runner gates](../vibearr_runner/gates.py),
  [report validation](../runner_control/gate_api.py) and eligibility displays.
  Check the weekly limit before claim, model probe and each new prompt, even
  without a budget. Require remaining usage strictly above the reserve, default
  zero. For the pilot, allow only policies with five-hour reserve and weekly
  drain both set to zero. Explain incompatible policies without modifying them.
  Preserve both windows and drain behavior for Codex and Claude.
- Hold the affected route on a quota error and refresh with backoff. Other
  approved profiles can take unclaimed work under existing turn rules. Never
  switch accounts, models or billing modes inside a claimed task.

### 4. Run a private review through the native adapter

- Wire [project approvals](../projects/access.py), [task routes](../runner_control/task_routes.py),
  shared selection, preflight grants and [runner dispatch](../vibearr_runner/shared_dispatch.py).
  Validate the exact model ID against the account listing and pin the credential
  version, model and worker binding. Reject unsupported roles on both sides.
  The **Review PRs** row also feeds factory reviews. Until those roles qualify,
  reject factory fixes that would use GeminiCLI for review or decision.
- Extend [native task launch](../vibearr_executor/native_task.py) and registered
  profiles. Use the [private review contract](runner-execution-policy.md) with
  an empty working directory, fixed prompt and canonical input. Send one JSON
  user event on stdin and close the pipe. Use [headless streaming](https://antigravity.google/docs/cli/headless/)
  with `--input-format stream-json --output-format stream-json`, an explicit
  `--model` and a bounded `--print-timeout`. Keep source out of arguments.
- Pin [CLI settings](https://antigravity.google/docs/cli/reference/) including
  `useG1Credits: false` and strict tool permissions. Disable slash expansion,
  hooks, plugins, MCP, subagents, shell, file and web tools. Reject API keys,
  Cloud billing, alternate endpoints and repository overrides. Prove these
  restrictions on the current worker boot.
- Add a parser to [NativeCLIAdapter](../vibearr_runner/native_cli.py). Require
  one conversation, matching model, one successful terminal result, zero exit
  and the worker's protected receipts. Validate the full response against the
  review contract for reviews and the existing greeting probe for authentication.
  Reject tool activity, permission denials even on exit zero, malformed or
  truncated output and conflicting results. Reconcile an interrupted operation
  before any retry.

### 5. Expand only after the pilot passes

Qualify private analysis next with its separate no-execution proof. Then add
private fixes with read-only intake, a writable builder and trusted validation.
Test independent review using an already approved reviewer. Qualify GeminiCLI
factory reviewers and decisions separately under [native conformance](native-factory-conformance.md).
Keep GitHub publication under existing explicit grants and all merges human.

## Acceptance and rollback

- **Offline Docker checks.** Run `bash test.sh`, `bash deploy/docker/checks.sh boundary`
  and `bash deploy/docker/checks.sh operations`. Cover stale credentials, duplicate
  logins, concurrent claims, quota equality and resets, hostile input, CLI errors,
  cancellation, restart and restore. Verify existing providers still work and
  capture desktop and mobile screenshots showing **GeminiCLI** consistently.
- **Separately authorized live check.** Follow [Docker readiness](docker-operations.md#qualification-and-readiness)
  on the actual worker boot with only the test project eligible. Prove the
  selected account and model, then review small and near-limit synthetic PRs
  with known findings at both ends. Fail explicitly on incomplete input.
  Verify the private result, unchanged source, zero GitHub writes and subsequent
  quota reading. Test renewal and interruption without replaying a prompt.
  Keep ordinary processing disabled until acceptance passes.
- **Rollback.** Disable the GeminiCLI profile, drain and reconcile active work,
  withdraw grants and disconnect the login. Preserve history and other accounts.
  For a schema downgrade, restore matching images and the verified pre-upgrade
  [backup](docker-operations.md#drain-backup-and-upgrade).
