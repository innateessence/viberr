# Disposable build-plan trials

Run `bash deploy/docker/checks.sh trial-builds` from the repository root. The
checks use one qualified disposable worker and its runner package mediation.
They download public, digest-pinned inputs during setup and run the candidate
checks offline. Reports are written to `trial-builds.json` and
`trial-builds.log` in the checks output directory.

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
