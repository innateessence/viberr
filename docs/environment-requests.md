# Automatic environment requests

The Automatic intake proposal uses schema version 1. Use `tool_requests` with
an empty `packages` array when the worker should resolve tools. List the test
commands and required outputs in `checks`. Use repository-relative `cwd`
values and list manifests, lockfiles, version files and test entrypoints in
`inputs`.

```json
{
  "schema_version": 1,
  "tool_requests": [
    {"name": "node", "version": "22.14.0"},
    {"name": "npm:uglify-js", "version": "^3.19.0", "root": "web"}
  ],
  "packages": [],
  "inputs": [
    {"path": "web/package.json", "sha256": ""},
    {"path": "web/package-lock.json", "sha256": ""},
    {"path": "web/test.mjs", "sha256": "", "dependency": false}
  ],
  "checks": [
    {
      "cwd": "web",
      "argv": ["${TOOLS}/node/bin/node", "--test", "--test-reporter=junit", "--test-reporter-destination=reports/tests.xml"],
      "evidence": [{"kind": "junit", "path": "source/web/reports/tests.xml"}]
    }
  ]
}
```

Requests allow up to 24 tool selections. Built-in tool names take exact numeric
releases. npm requests use `npm:name` or `npm:@scope/name` and a stable exact
version or a single `^` or `~` range, such as `^3.19.0`. The root defaults to
`.`. Use distinct roots for projects with conflicting versions and one request
per tool in each root. Resolution sorts the selections by root and name. The
expected npm package target is `npm/<name>` for the default root and
`roots/<root>/npm/<name>` for a nested root, including the scope in the name.
The bound setup owns `roots/`. Candidate dependency locks must install their
packages elsewhere in the tool tree.

An empty input digest asks the runner to hash the inspected file. Leave the
digest empty for an anticipated path on a plan-only base. The candidate must
provide the path. Automatic checks also discover conventional manifests and
locks. Baselines with a version 2 receipt also discover common version selectors
such as `.node-version`, `.nvmrc` and `.tool-versions` across roots. A changed or
new dependency input requires exact resolution before checks can run.

The proposal may request package identities. Publisher authorization comes
from the frozen execution policy. The authenticated setup path returns exact
pins for the version 2 build plan. Its version 2 receipt records the operation,
source digest, normalized tool-request digest, original proposal digest,
policy digest, worker boot, catalog digest, receipt digest and package digest.
Intake output cannot supply that receipt.
The runner retains the checks and their evidence paths with the resolution.
Existing accepted plans and receipts remain readable for verification and
follow-ups.

Scoped requests and npm constraints require the worker resolver integration.
The original worker continues to prepare the exact built-in releases it supports.
