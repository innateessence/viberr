# Gradle environments

Automatic JVM preparation uses the repository's Gradle wrapper release and an
exact Linux x64 Corretto JDK. The trusted fetcher translates a canonical Gradle
wrapper archive identity to the approved Gradle mirror. It compares a source
`distributionSha256Sum`, when present, with the publisher's integrity metadata.
The worker launches the pinned Java executable and Gradle launcher. It binds the
wrapper and `.java-version` to the candidate and keeps Gradle cache and build outputs in disposable scratch.
Gradle archive integrity requires an independent SHA-256 already present in the
frozen source wrapper or an existing reviewed archive pin. The approved mirror
serves the archive and its checksum for comparison. Fresh candidates must keep
the original verified Gradle and JDK archive pins.

Gradle runs offline against a read-only Maven repository for each approved
publisher declared in the project. The trusted worker authorizes exact artifact
paths from supported literal dependency declarations, ordinary Gradle locks and
previously attested Maven POMs or Gradle module metadata. Gradle diagnostics
suggest which of those paths are missing. A separate setup operation asks for
only the authorized paths, bound to the original source, policy, worker boot,
preparation receipt and deadline.
Each retry uses a fresh workspace, with limits on Maven identities, transferred
bytes and elapsed time.
Candidate verification
reuses the frozen check commands and resolves changed Gradle dependency inputs
against the exact candidate.

An Automatic proposal requests `gradle` and `corretto` for the same project
root. Use an approved Maven repository declared by the build. In the Gradle
check arguments, put the exact JDK executable first. Pass its classpath to the
resolved Gradle launcher, `org.gradle.launcher.GradleMain`, a scratch project
cache, `--offline`, `--no-daemon` and `--init-script` with
`${TOOLS}/gradle/viberr-offline.init.gradle` at the selected tool root. For the
8.14.3 fixture, the launcher is
`${TOOLS}/gradle/lib/gradle-gradle-cli-main-8.14.3.jar` and the executed test
report is `scratch/gradle-output/test-results/test/TEST-fixture.TariffTest.xml`.

Maven Central and Google Maven supply the artifact metadata supported here. Some
releases only publish SHA-1, including checked Central artifacts for
`commons-lang3` 3.18.0. These need an existing reviewed strong pin. The Gradle
Plugin Portal and the Android SDK repository require separate publisher
approval. An Android SDK request holds for license approval, and the modern
Compose build remains blocked on those conditions. The existing reviewed
Android fixture remains a separate legacy path. See the disposable Compose
measurements for the required SDK components and observed size limits.
[Automatic environment probes](../deploy/docker/trial_builds/automatic_env/README.md)

## Plain JVM evidence

Run the disposable probe with a local immutable checks image containing Python
3.12. The script creates private Docker resources for the verified blobs and
uses fresh network-disabled containers for each Gradle invocation.

```sh
bash deploy/docker/trial_builds/jvm/run.sh <checks-image>
```

The cold build used Gradle 8.14.3, Corretto 11.0.28.6.1 and JUnit 5.12.2.
Gradle reported exact Maven identities in eight rounds, yielding 29 verified
Maven files. A candidate changed the JUnit BOM to 5.13.4. Eight additional
rounds verified 23 Maven files, with six reusable files already available.
Both builds reported two executed tests, zero skips and zero failures. The
probe uses direct TLS for publisher reads in its separate fetch container. The
worker uses its scoped HTTPS tunnel for acquisition.

The operator check uses the real runner and current qualified worker boot in a
new disposable Compose stack. It prepares the baseline, changes the JUnit BOM,
reconciles the candidate under the original tool pins and check commands, and
independently verifies both exact committed fixture trees. It uses the test
stack's scoped package mediation and produces `trial-jvm.json`.

```sh
bash deploy/docker/checks.sh trial-jvm
```
