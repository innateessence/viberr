# Factory settings and review routing

Factory execution is disabled by default. Existing native configuration continues
to work without role capabilities. Enabling factory execution requires qualified,
boot-bound worker profiles; a setting does not grant tools or establish readiness.

With factory execution enabled, reviewers and the decision role default to the
model in the code runner’s [Review PRs row](runner-settings.md#models-and-schedules).
Set that row to **Same as fixes** to inherit the project’s effective fix connection.
Required reviewer and decision roles hold fixes when the review row is disabled
or selects a different connection. Intake, specification and build default to
the effective fix model.

Use the project's existing runner override form to replace `Factory` with JSON:

```json
{
  "schema_version": 1,
  "enabled": true,
  "max_repairs": 2,
  "roles": {
    "reviewer-code": {
      "model": "gpt-5.5",
      "instructions": "Check the acceptance criteria and changed tests."
    }
  }
}
```

Select a model supported by the configured native provider. Explicit role models
take precedence over the defaults. Roles share the effective implementation
backend and account and inherit implementation instructions unless the role
supplies its own. Role settings cannot select another account, backend, executable,
network policy or tool grant. The resolved configuration and
existing credential metadata are frozen in the run's claim snapshot. Editing an
override invalidates preflight's revision and applies to later attempts.

Code review always runs. Trusted changed paths and intake surfaces add security
or both UX/UI reviewers. Renames inspect both old and new paths; deletions retain
their affected path. Unknown changes require every registered reviewer at high
risk. Path rules may add reviews but cannot remove the built-in safety routes or
protected validation paths. A prior round's requirements remain when routing a
changed candidate under the same frozen settings.

Built-in security routes cover root and nested authentication, credential,
security and middleware modules; trusted runner/control/app code; queue authority;
and dependency manifests. Ordinary project model code can still require only code
review. Replacement rules cannot remove these security routes. The 100-entry
rule/protected-path limits include required defaults, so accepted frozen settings
remain valid when normalized again.

Trusted Git diff callers must retain both sides of renames, for example with
`git diff --name-only --no-renames -z <base> <head> --`, and pass deleted paths to
the router. Plain `--name-only` with rename detection can omit a security or UI
source path; the router cannot reconstruct a path the caller discarded.

Routing records contain rule, path-inventory and factory-settings digests. The
factory lifecycle persists them as immutable role artifacts bound to the current
run, specification and candidate; the settings digest does not replace the full
configuration-snapshot digest. New candidates need fresh validation and reviews.
Missing qualified role/browser capability prevents the corresponding dispatch;
model claims and advertised booleans do not substitute for worker-boundary proof.

Protected-path changes remain subject to the trusted validation-profile and
separate qualification policy. Routing marks them for security review; it cannot
authorize replacing checks. Factory repairs use the minimum of the frozen factory and execution-policy
allowances and a hard maximum of two. An explicit zero allows no repairs. Every PR still requires a human merge.
