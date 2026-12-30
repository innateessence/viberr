# Automatic npm environments

Automatic projects can use an ordinary npm v3 `package-lock.json` or
`npm-shrinkwrap.json`. Request a Node release for the project root and give
Automatic the repository's manifest, lock and check commands. The pinned Node
runtime includes npm. Multiple roots can select different Node releases.

The compact v2 plan binds the manifest and lock by digest and records the
selected Node tool for each root. The setup worker reads the complete transitive
closure from those inputs. It accepts canonical npm registry tarballs with
SHA-512 integrity and selects optional packages for the worker's Linux platform.
Older v3 locks can omit `libc`. The worker checks the archive's platform metadata
and lets npm apply its normal optional dependency rules during installation.

The image-owned fetcher downloads archives through the existing npm registry
grant. Verified files enter the root-private worker cache under a sealed setup
receipt. The matching validation operation rechecks the archive bytes and
inspects their identity, paths, platform and expansion bounds. It stages the
archives in npm's scratch cache and runs `npm ci --offline`. The npm cache,
installed dependencies and lifecycle hook output remain in the disposable
validation workspace. The check commands can use `npm run` or a binary under
`node_modules/.bin`. Install hooks and repository checks execute in the offline
worker slot.

The existing build plan package, byte and cache ceilings still apply. An npm
closure can use up to 1,024 distinct archives within the shared cache ceiling,
without writing each archive into the plan or result. The worker stages npm
cache entries in batches of 32. npm configuration files in the project or its
ancestors, linked or bundled dependencies, npm workspaces, overrides and
non-registry dependency sources are unsupported in this path. Legacy Automatic
scoped package manifests retain their original behavior.

## Disposable acceptance

Run the fixture commands from the repository root. They require Docker and use
separate acquisition and offline containers.

```sh
bash deploy/docker/trial_builds/npm_environments/run.sh terser
bash deploy/docker/trial_builds/npm_environments/run.sh zeus
bash deploy/docker/checks.sh trial-npm
```

Terser starts with a manifest and generates an ordinary v3 lock using the npm
resolver from the verified Node release. Each offline round can report missing
registry package identities. A separate image-owned fixture process acquires
bounded publisher metadata for those names. The fixture checks the generated
lock against that metadata, verifies the archive integrity, stages the lock as a
project file, and runs the real CLI. It repeats with a changed dependency
version. The fixture also verifies that tampered bytes or a missing archive
stop preparation before lifecycle hooks run.

When one project has an existing `package.json` and no npm lock, Automatic can
generate its ordinary lock during intake. An offline worker requests additional
registry identities through sealed preparation results, subject to the original
setup deadline, 12 metadata rounds, 128 distinct metadata requests and a
32 MiB metadata allowance. Before dispatching the builder, the worker verifies
the generated lock's archives and runs offline npm installation on a disposable
copy of the project. The builder receives the tested lock as a read-only input
and copies it into the intended repository path. The first
candidate must contain the same bytes so the lock enters the reviewable diff.
On a plan-only base the first candidate can provide its manifest and lock for
ordinary independent validation.

The disposable runner probe in
`deploy/docker/trial_builds/npm_environments/worker_probe.py` exercises
preparation, the install probe and independent validation on a qualified test
worker. It compares the worker-generated digest to a stock npm fixture lock,
commits those exact bytes locally and verifies the real UglifyJS checks.

The Zeus fixture reuses the existing measured project and its original lock.
It installs the closure, runs a Node JUnit test and builds a ZAB. The acceptance
check reads the ZAB manifest and its nested device archive and verifies the
compiled demo page. The fixture uses the single Balance device entry from the
checksum-pinned catalog in the measurement. The catalog and its staging remain
fixture inputs. The worker has no vendor catalog grant for Automatic projects.
[Zeus build measurements](../deploy/docker/trial_builds/automatic_env/README.md)
