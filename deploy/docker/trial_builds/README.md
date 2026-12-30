# Disposable build-plan trials

Run `bash deploy/docker/checks.sh trial-builds` from the repository root. The
checks use one qualified disposable worker and its runner package mediation.
They download public, digest-pinned inputs during setup and run the candidate
checks offline. Reports are written to `trial-builds.json` and
`trial-builds.log` in the checks output directory.

## Automatic environment intake

The environment intake trial uses two projects with different releases of the public
UglifyJS npm CLI on the same qualified worker boot. The runner reads each
project's tool requirements from its committed source. The registry resolver
verifies the release and the worker runs the published launcher offline before
the builder starts. The builder and independent verifier minify the exact
candidate and run two Node tests, including a test of the minified output.
The worker image has no UglifyJS package or release pins.

The second version is supplied to the runner after worker qualification.
Set `VIBERR_ENVIRONMENT_INTAKE_SECOND_VERSION` to choose another published
release. The fixture also covers a missing CLI followed by a successful
correction, a lost model launch response, a repeated unavailable version,
a quota hold on the corrective prompt, an exhausted repair allowance and
cancellation. `environment-intake.json` records the worker image
and boot, launch counts, the failed setup and successful probe receipts, and
the exact candidate and independent check evidence.

When intake selects packages from an existing committed artifact lock, the
runner verifies that exact plan and requires a sealed offline preparation
before accepting intake. Existing verified baselines still retain their
original receipts.

## Supplied build plans

The Android and watch fixture uses Corretto 11, Gradle 7.0.2, Kotlin 1.4.32,
Android Lint 27.1.3, the Debian Android API 23 platform, AAPT2, D8, and
apksigner. Its executable `check.sh` runs the Kotlin unit tests, Android Lint,
debug APK assembly and signature verification, and the npm-locked watch tests
on Node 22. The Gradle tasks invoke the Android CLI tools directly. This
exercises an actual build and tests without requiring the Google SDK Manager
agreement or qualifying any particular Android Gradle Plugin, modern SDK,
device, or repository. The fixture creates its debug signing key in disposable
build storage.

The unrelated Go fixture uses Go 1.24.11 to test and build a CLI. It resolves
`github.com/google/uuid` from a local Go module proxy using its committed
`go.mod` and `go.sum`. The changed lock replaces v1.5.0 with v1.6.0. The
driver also runs a failing Go assertion and an Android layout that triggers a
real Lint error.

`tools.lock` pins version, URL, SHA-256, and byte size for the upstream tool
archives and individual files used by the supplied plans. The worker's
`tool_maven.lock` records the Maven closure for Kotlin, JUnit, and Android Lint.
Gradle's official distribution
URL redirects. The fixture uses the direct mirror URL with the SHA-256
[Gradle published for 7.0.2](https://gradle.org/release-checksums/#7.0.2).

The supplied Android fixture reuses the toolchain resolved by the Automatic
case and fetches its separate npm package. The Go fixture runs cold and warm.
Both use fresh writable directories. The report includes downloaded bytes,
wall time, sampled worker memory and workspace peaks, and exact source
digests. The driver cancels a two-package setup after the first verified
download and checks that the later Automatic and supplied setups download
both packages again. Validation probes reject access to private
worker state and the runner proxy, and the driver checks that passing and
failing checks preserve their exact source artifacts. The disposable Docker
run owns the cache and synthetic control credentials.

## Automatic checks

The first Android build starts from a committed [PLAN.md](automatic/PLAN.md).
The controlled Sol intake reads the plan from its source archive and proposes
checks with Android, Corretto and Node releases selected from its prompt's tool
catalog. It asks for more information when the watch test requirement or the
advertised Node release is missing. The qualified worker starts with an empty
package cache and downloads and verifies the releases before the task branch
exists. The runner freezes the
resolver receipt, packages and checks before the controlled Sol builder
exports the first candidate. That candidate uses the worker's local Maven
repository and Node's built-in test runner. Its source tree contains no
artifact pin manifest. The runner imports the builder output into a disposable
Git repository and runs the frozen checks twice against the same commit. The
independent pass uses fresh operation IDs and satisfies the build gate for the
ordinary issue lifecycle with factory review disabled. The rehearsal ends before
any publication request.
Live GitHub publication requires separate project authorization.
The report records the resolver, builder and independent receipts, along with
the exact base and candidate commit and tree IDs.

A v2 boundary probe checks credential, tool-write and network isolation. Two
direct tool invocations run the Kotlin and Node suites and write separate JUnit
reports.
The executable build script runs Android Lint, debug APK assembly and signing
verification. The receipt records the lint XML and the signed debug APK with
its binary Android manifest, compiled DEX, resources and signature. This
fixture measures compilation, unit behavior and packaging. Android UI and
watch-device behavior require a qualified capture environment.

Separate snapshots break Kotlin, watch, lint and assembly. A successful no-op
script lacks the required outputs. A second replacement script can write
plausible passing JUnit, but the genuine watch assertion fails before the
script runs. A watch suite with two skipped tests exits zero and fails
trusted validation. Each failed snapshot produces zero publication evidence.
The driver also verifies that the passing report cannot be reused for a
different snapshot. It cancels a running v2 boundary probe and records the
worker's termination receipt.

An unrelated Automatic case builds the Go CLI in a different working
directory, consumes an exact artifact lock through the local module proxy,
and runs two black-box tests through the pinned Node test harness. It repeats
with the UUID dependency changed from v1.5.0 to v1.6.0 and a deliberately
broken assertion. Both ecosystems reuse the supplied-plan downloads.

## Modern mobile environment probes

The [mobile environment probes](automatic_env/README.md) run separately from
the supplied-plan rehearsal. They record real package acquisition, offline
Zeus build attempts, and the prerequisites for Android and Zepp OS screen
capture under the Docker boundary.
