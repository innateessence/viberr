# Disposable build-plan trials

Run `bash deploy/docker/checks.sh trial-builds` from the repository root. The
checks use one qualified disposable worker and its runner package mediation.
They download public, digest-pinned inputs during setup and run the candidate
checks offline. Reports are written to `trial-builds.json` and
`trial-builds.log` in the checks output directory.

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
archives and individual files. `maven.lock` pins the Maven closure needed to
compile Kotlin, run JUnit, and run Android Lint. Gradle's official distribution
URL redirects. The fixture uses the direct mirror URL with the SHA-256
[Gradle published for 7.0.2](https://gradle.org/release-checksums/#7.0.2).

Both fixtures run cold and warm with fresh writable directories. The report
includes downloaded bytes, wall time, sampled worker memory and workspace
peaks, and exact source digests. The driver cancels a two-package setup after
the first verified download and confirms that neither package is reusable in
the subsequent cold setup. Validation probes reject access to private
worker state and the runner proxy, and the driver checks that passing and
failing checks preserve their exact source artifacts. The disposable Docker
run owns the cache and synthetic control credentials.

## Automatic checks

The same command then runs the Automatic scenarios with the verified package
downloads from the supplied-plan cases. The pinned base contains only
[PLAN.md](automatic/PLAN.md). The native issue lifecycle freezes the controlled
intake response before the controlled builder exports the first candidate.
Gradle resolves its exact direct coordinates from the Maven artifact lock.
The paired npm inputs bind the npm package manifest. The runner imports the
builder output into a disposable Git repository and runs the frozen checks
twice against the same commit. The independent pass uses fresh operation IDs
and authorizes delivery. The report records both receipts and the base and
candidate commit and tree IDs.

A v2 boundary probe checks credential, tool-write and network isolation and
prepares the watch dependencies offline in scratch. Two direct pinned-tool
invocations run the Kotlin and Node suites and write separate JUnit reports.
The regular executable check script then performs the full build contract,
including separate Kotlin and watch tests, Android Lint, debug APK assembly
and signing verification. The receipt records the lint XML and the signed
debug APK with its binary Android manifest, compiled DEX, resources and
signature.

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
