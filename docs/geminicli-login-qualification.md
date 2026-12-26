# GeminiCLI login qualification

GeminiCLI is blocked on a supported, stable Google account identifier and an
isolated handoff of CLI-managed sign-in state from runner to worker. Both are
required before Connections can save a GeminiCLI login or native execution can
use one.

## Check the bundled CLI offline

Build and run the disposable image from the checkout. The CLI gets a fixed
environment, a temporary home, no external network, and no volumes.

```sh
docker build --target geminicli-qualification --tag viberr-geminicli-qualification:local .
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true --user 10001:10001 \
  --memory 384m --pids-limit 32 --cpus 1 \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=32m \
  viberr-geminicli-qualification:local
```

The JSON report compares the CLI version with the image's pin and checks login
and logout help. With a fresh home, it requires the signed-out responses from
`agy login --status`, `agy models`, and `agy usage --json`, then checks that
`agy logout` reports no session to remove. The report includes exit codes and
check outcomes. `offline_checks_passed` describes these diagnostics.
`production_qualified` is always `false`.

The disposable image bundles Antigravity CLI **1.6.3**. The signed-out check ran
on Linux x86-64. The installer checks the Linux ARM64 archive against its pinned
checksum. ARM64 worker boot qualification remains pending.

## Review and allowance fixtures

Docker tests exercise the weekly usage parser with synthetic zero-turn data,
reject unsupported windows or resets, and apply
the reserve at the claim and prompt gates. The parser requires an independently
verified mapping from the selected account's exact model IDs to its weekly
Gemini bucket. Model names displayed in the interactive usage panel cannot
establish that mapping. Live signed-in quota and catalog evidence remains open.
[Weekly usage parser](../viberr_runner/geminicli_usage.py)

The private review fixture passes canonical review input to a synthetic process
and validates the streamed
finding. The parser requires one selected model and an empty tool registry
(`tools: []`) in the initial event. The actual CLI must demonstrate that it can
emit that registry and enforce the tool and network policy on the qualified
worker boot. [Private review fixture](../deploy/docker/test_geminicli_contract.py)

## What the supported interfaces expose

- Google documents sign-in by URL and code with `agy login --no-browser`, a
  binary signed-in check through `agy login --status`, and `agy logout` for
  clearing saved credentials.
  [CLI sign-in guide](https://antigravity.google/docs/install/?tab=cli),
  [CLI reference](https://antigravity.google/docs/cli/reference/)
- Google describes an unlocked Secret Service keyring and a session D-Bus for
  keyring access in headless Linux. ACP reuses the local CLI login. The
  empty-home checks work without a session bus. Supported handoff to a worker
  container remains unverified.
  [Linux troubleshooting](https://antigravity.google/docs/cli/troubleshooting/),
  [ACP authentication](https://antigravity.google/docs/ide/extensions/acp/)
- The documented status-line JSON includes an account email. Google says an
  email can change and
  requires a stable subject to identify an account. The sign-in, status-line,
  and ACP documentation reviewed here exposes no such identifier.
  [Status-line JSON](https://antigravity.google/docs/cli/statusline/),
  [Google account identifier guidance](https://developers.google.com/identity/openid-connect/openid-connect#obtainuserinfo)
- Google permits using the unmodified CLI headlessly. The CLI must retain
  ownership of OAuth credentials and provider requests.
  [Antigravity additional terms](https://antigravity.google/terms/)

## Authorized account discovery and activation evidence

An operator can authorize a model-free discovery check of the pinned CLI's
official account interfaces in a disposable Docker project. Start with empty
state and no repository input. Use the provider's documented storage dependency
for the selected release. For Secret Service, use an isolated session bus and
keyring inside the disposable runtime. If Google supports file-backed storage,
use its documented isolated state boundary. Keep sign-in challenges, account
identifiers, credentials, and raw output out of saved reports. Live account
attestation remains pending.

1. Authorize sign-in separately. Use the CLI's no-browser flow through the
   scoped sign-in proxy. Look for a supported CLI interface that reports the
   selected personal plan and a stable account identifier. A login that
   succeeds without this evidence can establish the sign-in flow only.
2. Stop the staging process, restart the isolated runner, and verify the same
   identity via the supported CLI interface. If the provider supports isolated
   state transfer, pass only the selected opaque state to a disposable worker
   home. Verify that a fresh home without that state stays signed out and that
   the admitted home reports the same identity.
3. Verify that CLI-managed renewal preserves the identity. Use a separately
   authorized second account to prove that an account switch changes the
   identity the CLI reports. Confirm that logout clears the selected state and
   another fresh home remains signed out.
4. Capture redacted model IDs and quota observations through the official
   `models` and `usage --json` commands, with proxy observations confirming no
   inference requests. Verify how the model IDs map to the selected account's
   weekly Gemini allowance, including its units and reported reset.

Activation requires supported identity and handoff evidence, as well as the
model, quota and containment proof on the current worker boot. A later,
separately authorized model check must pass the gates in the
[GeminiCLI pilot](plan.md#geminicli-pilot) before any private review.
