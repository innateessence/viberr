# Factory settings and review routing

New projects that fix issues require independent review by default. This uses the
full factory pipeline once. Projects can turn off that requirement when their
factory settings and execution policy otherwise permit it. Projects that already
use the factory retain its required gates. Factory execution requires qualified,
boot-bound worker profiles.

With factory execution enabled, reviewers and the decision role default to the
model in the code runner’s [Review PRs row](runner-settings.md#models-and-schedules).
Set that row to **Same as fixes** to inherit the project’s effective fix connection.
Required reviewer and decision roles hold fixes when the review row is disabled,
unavailable or lacks project approval. The project's **Review PRs** switch controls
incoming PR discovery. Intake, specification and build use the effective fix
connection and default model. Reviewers and decisions run in fresh read-only
sessions using the approved review connection.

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

Select a model supported by the role's provider. Explicit role models take
precedence over the defaults. Roles inherit implementation instructions unless
the role supplies its own. Role settings cannot select another account, backend,
executable, network policy or tool grant. Before a claim, the supervisor checks
both required connections and their allowance. The claim freezes the routes,
credential versions and role models. Each worker session receives only the
credential for its role. An authority change can hold or stop the active attempt
under its original deadline.

Code review always runs. The supervisor routes from the committed Git change and
the accepted intake assessment. JavaScript unit tests and Kotlin logic can use
the ordinary check and code-review path. Dependency manifests, Gradle build
files and JavaScript build configuration also get security review.

Web and native UI require both UX and UI reviewers. The supervisor inspects both
versions of affected source files for UI markers, including Android Compose,
Android layouts, Zepp OS widgets and Zepp OS pages. Renames account for the
source and destination. Deletions account for the removed source. Accepted
intake can add `web-ui`, `native-ui`, `android-ui`, `zepp-os-ui` or `security`.
Intake names each requested screen platform even when the repository still needs
its first application files. The older `ui` surface uses the visual requirements
identified by the inspected change. Projects can add rules for their own path
conventions. Unknown changes require every reviewer at high risk and stop
delivery until the project can establish the affected surface. A repair retains
the prior reviewer and visual requirements and gathers fresh proof for its new
candidate.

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
configuration-snapshot digest. The app checks the route against the saved Git
inventory and accepted intake before reviewers can start. The decision references
the required evidence for its candidate and round.

The supervisor freezes a review plan from the exact base and candidate Git
objects. One batch gets one session per required reviewer, with its final report
authenticated by the native result. Larger changes run
each required reviewer against every batch, followed by a separate synthesis
session. A large file can span batches. The private workspace manifest records
old and new paths, Git object identities, modes and the sections in each batch.
Reviewer prompts carry binary content hashes and pinned base provenance. A
binary whose provenance cannot be verified blocks review.

Synthesis receives all batch findings, summaries and related paths. The
reviewer checks interactions against the exact read-only candidate. When the
complete patch exceeds the synthesis input allowance, the runner includes the
exact prior patch sections for referenced, deleted and renamed files and every
section that removes prior lines or records an executable mode change. Current
source remains available to the reviewer in the read-only candidate. Required
prior evidence that cannot fit blocks synthesis. The runner carries every batch
finding into the final artifact. History records one immutable artifact per
reviewer and round, with references to the native receipts for the batches and
synthesis. The app and supervisor verify that complete chain
before repair, decision or publication. A retry reuses completed work only if
the candidate, role, routing and inputs still match. A missing receipt, changed
input or exhausted schedule, subscription allowance or execution deadline holds
the run. Review inputs that exceed the bounded batch or evidence limits also
block completion.

Web visual proof uses qualified Chromium and a registered browser harness. The
production harness captures the Viberr application's root page. Reviewers check
that the capture covers the affected surface and block when the harness is missing
or its capture is irrelevant.

Linux desktop visual proof uses an independent Automatic `native-x11` check.
The worker runs the exact committed Python render entrypoint with
`python -I "${SOURCE}/path/to/render.py"`, captures the live X11 window twice and
seals a reproducible image. Use a scratch PNG destination and keep the project's
separate JUnit evidence. Reviewers verify that the entrypoint renders the affected
screen. A mixed change requires compatible proof for every affected platform.
Each UX and UI review invocation binds the exact capture references in its
worker manifest. The app checks those references before approving dispatch.

Android and Zepp OS screen changes wait for a compatible offline renderer that
can capture the exact candidate's production UI on a qualified worker. A screen
platform identified during intake holds the run before specification and build.
The runner checks the committed candidate before validation in case intake missed
the screen change. Automatic runs report **Waiting** when the required renderer
is unavailable. Fixed-profile runs finish with a failure that names the missing
renderer. Requeue manually after the worker qualifies a compatible renderer.
The current worker qualifies Chromium and X11. Android and Zepp
OS require their own rendering runtimes. JUnit reports, successful builds, static
images, Android Studio previews and mocked watch APIs cannot satisfy the screen
gate. Physical device behavior is manual verification and appears under
**Remaining verification** in publication where applicable.

Android native-graphics testing can exercise production Compose on the JVM.
To use that route for protected evidence, the worker needs an independent capture
boundary. The Android Emulator also offers software execution for x86 images.
A compatible offline image and repeatable capture under the worker's device and
resource limits still need qualification.
[Android Robolectric guidance](https://developer.android.com/training/testing/local-tests/robolectric) ·
[Android Emulator options](https://developer.android.com/studio/run/emulator-commandline).

The Zepp OS Linux Simulator can run an application for a target watch after
installation of its separate device simulator. A worker qualification needs a
pinned simulator and target bundle, offline installation of the exact candidate
and an independently captured frame.
[Zepp OS Simulator guide](https://docs.zepp.com/docs/guides/tools/simulator/).

Code-only changes to Android or Zepp OS projects still use Automatic platform
checks. Run each platform's checks from its project directory. For Android, a
Gradle command in a parent directory can also target the module with explicit
test, lint and assembly tasks. Android requires JVM unit tests with JUnit,
Android lint and an APK with a binary manifest and DEX. Zepp OS requires Node
unit tests with JUnit and a Zeus-built ZAB. The worker checks its manifest and the
nested device archives for their declared package contents. Keep applicable lint
and other checks the project has already frozen. The worker binds these reports
and package checks to the exact committed candidate before independent review.
Publication keeps physical-device verification pending for a platform change.

Native capture requires the worker's Linux Docker image on x86-64 or ARM64 with
Xvfb, libX11 and Landlock ABI 3 or later. The renderer uses a separate worker
identity, read-only source and private scratch storage. During initial intake
for a new issue, a cached Automatic baseline can gain one native capture check
and its committed entrypoint. The previously verified commands and inputs stay
part of the frozen checks. Repairs and base refreshes use that accepted
verification plan.

Protected-path changes remain subject to the trusted validation-profile and
separate qualification policy. Routing marks them for security review; it cannot
authorize replacing checks. Factory repairs use the minimum of the frozen factory and execution-policy
allowances and a hard maximum of two. An explicit zero allows no repairs. Every PR still requires a human merge.
