# Modern mobile environment probes

Run from the repository root on Linux amd64 with Docker and cgroup v2.

```sh
bash deploy/docker/trial_builds/automatic_env/run.sh zepp
bash deploy/docker/trial_builds/automatic_env/run.sh android
bash deploy/docker/trial_builds/automatic_env/run.sh zepp-renderer
```

The commands print the report directory. An optional second argument is a new
output directory. The probes use the pinned Python 3.12 image and a fresh
private Docker bridge for the publisher reads. The image runs as a non-root
user with empty capabilities and a read-only root filesystem. The Zeus build
runs with Docker networking disabled, a fresh home, and the 512 file descriptor
ceiling. Source and cache bytes enter over tar streams. The probes do not start
the Viberr services or run the qualification OOM test.

The acquisition cgroup uses the runner's 512 MiB memory ceiling and one CPU.
The offline phase uses the worker's default 8 GiB, two CPUs and a 2 GiB
workspace tmpfs. These are independent probe containers, so measured peaks
represent those probe processes and cgroup file cache. Acquisition stages
verified blobs in scratch and records runner-sized memory. It does not measure
the production runner's proxy overhead. The workspace peak samples tmpfs
allocation every 50 ms. Reported archive expansion sums archive member sizes
before package-manager installs. A repeat receives the same verified blobs
with a fresh workspace and npm cache.

## Android Compose and Android screen

The [Compose project](compose) targets Android API 36 with Android Gradle
Plugin 8.13.2, Gradle 8.13, JDK 17, and Kotlin 2.2.21 with its Compose compiler
plugin. Once the approved SDK and full dependency closure are staged, the
project command is `gradle --offline --no-daemon testDebugUnitTest lintDebug
assembleDebug`. The fixture uses its production activity to display the DEMO
label. No build, test, lint, APK or Android capture was produced by this
probe. The published SDK metadata binds the required archives to the Android
SDK Agreement, which requires prior acceptance for use.
[Android SDK Agreement, §§2.1–2.2](https://developer.android.com/studio/terms) ·
[Android Gradle Plugin versions](https://developer.android.com/build/releases/about-agp).

On 2026-12-29 the Docker probe obtained the following sizes from Google's
public repository metadata. Both manifest reads succeeded before any licensed
archive use. The build SDK subtotal is 137,408,233 bytes for the three SDK
archives, before adding Gradle, the JDK, Maven packages, or materialization.
The probe records archive checksums and license references. Expansion, cache
usage and build memory remain unmeasured.
[SDK repository](https://dl.google.com/android/repository/repository2-3.xml) ·
[Android system images](https://dl.google.com/android/repository/sys-img/android/sys-img2-3.xml).

| SDK input | Compressed bytes |
| --- | ---: |
| API 36 r02 platform | 65,878,410 |
| Build Tools 35.0.0 for Linux | 61,958,799 |
| Platform Tools 37.0.3 for Linux | 9,571,024 |
| Emulator 16970787 for Linux x64 | 350,068,887 |
| Android 36 r02 generic x86_64 system image | 844,217,077 |

The Android renderer stops at the same SDK agreement. The x86_64 image alone
exceeds both the per-artifact 384 MiB ceiling and aggregate 768 MiB download
ceiling. The image, emulator and Platform Tools total 1,203,856,988 compressed
bytes. The container confirmed that `/dev/kvm` is absent. Google documents
software CPU and graphics modes, which leave a path to try an offline capture
without devices after authorization. A full-size system image staged as a
project package already exceeds the current limits. The next lowest-cost probe
is a JVM Robolectric native-graphics capture of the real Compose activity from
locally staged artifacts, with the required inputs reviewed separately. Its
weight and capture fidelity remain to be measured. A production Android
renderer would still have to capture a changed candidate's screen and prove
the capture came from that exact candidate.
[Emulator acceleration](https://developer.android.com/studio/run/emulator-acceleration) ·
[Robolectric UI and screenshot testing](https://developer.android.com/training/testing/local-tests/robolectric).

For the build, the first required change is explicit operator authorization
for the applicable SDK terms and sources, followed by a cold acquisition and
offline build of the full Gradle closure. The published byte subtotal alone
does not justify a quota change.

## Zepp OS screen

The vendor's 2.1.4 amd64 Linux client passed download and pinned SHA-256
verification. The Debian archive reports 74,230,228 compressed bytes,
316,990,217 member bytes and `License: unknown`. Inspection observed the
generic QEMU executable and support files, with no device firmware in the
firmware directory. The separate Amazfit Balance runtime is required by the
vendor's install flow. The measured inspection used 166,596,608 bytes of
cgroup memory, 74,252,288 scratch bytes, and 5.567 seconds on the test host.
The package was inspected without running its installer, maintainer scripts
or proprietary executables.
[Simulator 2.x downloads](https://docs.zepp.com/docs/guides/tools/simulator/download/) ·
[Amazfit Balance runtime setup](https://docs.zepp.com/docs/guides/quick-start/simulator-dev/).

The 2.x client release removed the v1 virtual network interface setup. Vendor
Developer Bridge requires a Zepp login. The separate local simulator install
command is documented by the Zeus package. Offline, credential-free target
boot and package installation were not demonstrated. Obtain the exact target
runtime and vendor terms explicitly before running that test. The first
feasibility check should launch that runtime with a fresh home and no
network or device access, install the exact local ZAB, and capture its actual
`DEMO` frame. The current probe has no watch screen output and the watch
renderer remains unqualified.
[Developer Bridge authentication](https://docs.zepp.com/docs/v2/guides/faq/developer-bridge-mode/) ·
[Zeus local simulator install](https://www.npmjs.com/package/@zeppos/zeus-cli).

## Zeus watch build

Node 22.14.0, npm 10.9.2, Zeus 1.10.3 and ZPM 3.5.0 built the
Amazfit Balance demo twice with networking disabled. Its Node test passed
in both fresh workspaces. The unmodified Zeus CLI ran Rollup, converted the
project icon and compiled the app and page with QuickJS. The probe opened
each emitted ZAB, read its manifest and verified the nested
`device.zip` contained the fixture app and 1,264 bytes of compiled
`page/index.bin`. The two artifacts have different digests because the
packager records a build timestamp.

| Phase | Downloaded bytes | Expanded bytes | Verified blob hits | Duration (s) | Cgroup peak (bytes) | Scratch peak (bytes) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cold acquisition | 69,865,971 | — | 0 | 44.372 | 216,178,688 | 71,688,192 |
| First offline build | 0 | 316,740,310 | 706 | 17.128 | 990,486,528 | 515,575,808 |
| Repeated offline build | 0 | 316,740,310 | 706 | 17.432 | 989,630,464 | 515,584,000 |

The first failing plan limit is package count. The pinned lock has 829 npm
paths across target platforms. The Linux amd64 selection has 784 paths
backed by 704 distinct npm archives. npm installed 782 package paths in each
offline run. Node and the publisher device catalog bring the prefetch set to
706 artifacts. The transferred cache holds exactly 69,865,971 blob bytes.
Download, expansion, workspace, cache, and cgroup peaks stayed within their
corresponding byte ceilings without memory pressure.

A clean home with only the npm and Node inputs produced
`EAI_AGAIN upload-cdn.zepp.com`. Zeus tried to obtain the device catalog
before compiling. The trusted probe downloader acquires the publisher's
102,453-byte catalog alongside the locked archive inputs. An exact SHA-256
binds the catalog bytes. Each offline build then initializes the two cache
files that Zeus 1.10.3 normally writes, in its disposable home. The build
requires no Zepp login. This CDN access belongs to the disposable fixture.
Production policy does not grant the origin or catalog endpoint. An approved
production setup would need a separate publisher path and verification decision
before staging the catalog. The metadata supplies device properties for the
compiler. It does not contain the simulator's device runtime.
[Zeus CLI guide](https://docs.zepp.com/docs/guides/tools/cli/) ·
[Publisher device catalog](https://upload-cdn.zepp.com/zeppos/devkit/zeus/v1/devices.json).

MR 06 can reuse the ordinary npm lock and demo. A production resolver can
refine platform selection or split acquisition into bounded batches while
preserving the complete lock. The probe batches npm cache hydration in
groups of 32 to keep the 512-descriptor ceiling. Feeding all archive paths to
one npm cache invocation produced `EMFILE`. An explicit `@types/node`
development dependency satisfies the incompatible optional editor peer in the
unadjusted lock, where offline npm attempted another registry metadata lookup.
The fixture rehashes every downloaded or reused blob, disables install scripts
for this closure, and uses npm's normal offline locked installation.
MR 09 needs the separately acquired simulator firmware or an approved Android
rendering runtime before it can demonstrate a real screen.
