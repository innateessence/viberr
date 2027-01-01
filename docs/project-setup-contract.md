# Project setup request and worker evidence

New Automatic claims freeze version 1 of this contract and the qualified worker
recipe digest. They use the authenticated project acquisition, setup and
verification operations. Archived Automatic history retains its original
plans, profiles and receipts. See [environment preparation](environment-preparation.md)
for the project workflow.

## Propose a setup

`parse_request` takes a JSON object with all six top-level fields. This example
uses project-chosen names and two working roots.

```json
{
  "schema_version": 1,
  "inputs": [
    {"path": "desktop project/build.scroll", "sha256": ""},
    {"path": "desktop project/frame reader", "sha256": ""},
    {"path": "device project/launch checks", "sha256": ""},
    {"path": "device project/check case", "sha256": ""}
  ],
  "downloads": [
    {
      "url": "https://releases.example.org/rillforge-3-preview",
      "target": "desktop release/tool",
      "metadata_url": "https://releases.example.org/verified-index"
    }
  ],
  "setup": [
    {
      "cwd": "desktop project",
      "argv": ["./bootstrap", "${INPUTS}/desktop release/tool", "${SCRATCH}/needed"],
      "outputs": ["scratch/needed"],
      "requests": "scratch/needed"
    },
    {
      "cwd": "desktop project",
      "argv": ["./resolve", "Resolved inputs"],
      "outputs": ["source/desktop project/Resolved inputs"]
    }
  ],
  "checks": [
    {
      "cwd": "desktop project",
      "argv": ["${SOURCE}/desktop project/frame reader"],
      "evidence": [],
      "behavior": {
        "subject": "source/desktop project/frame reader",
        "cases": [
          {"stdin": "3\n", "stdout": "frame=24\n"},
          {"stdin": "41\n", "stdout": "frame=62\n"}
        ]
      }
    },
    {
      "cwd": "device project",
      "argv": [
        "${SOURCE}/device project/launch checks",
        "${SOURCE}/device project/check case",
        "${SCRATCH}/device results"
      ],
      "evidence": [{"kind": "junit", "path": "scratch/device results"}],
      "subject": "source/device project/check case",
      "verifier_inputs": ["device project/launch checks", "device project/check case"]
    }
  ],
  "handoff": ["source/desktop project/Resolved inputs"]
}
```

- The runner uses `bind_inputs` to fill empty digests from the exact inspected
  archive. On the base, `allow_anticipated=True` preserves an empty digest only
  for an absent file. Before candidate verification, the runner confirms every
  required file exists and checks the bound digests. A whole-source change
  triggers reassessment against the frozen requirements.
- A download target is an exact file path within the worker's read-only
  `${INPUTS}` tree. The optional `metadata_url` points the worker toward
  integrity evidence. The downloader must independently establish permission,
  provenance and the link to the exact bytes before the input is usable.
  The request accepts public HTTPS URL syntax and leaves origin, path, DNS and
  redirect policy to the trusted downloader. URL queries, fragments, embedded
  credentials, explicit ports and ambiguous traversal encodings are excluded.
- A setup step supplies ordinary arguments and a repository-relative working
  directory. A direct probe can declare zero output files. Optional
  `helper: {"path": "scratch/translator", "text": "..."}` stages a small
  literal file under scratch. The request digest binds its bytes and the worker
  discards it with the attempt. The worker runs project tools offline.
- The optional `requests` field names a declared scratch output. Its bytes must
  be the UTF-8 canonical JSON representation of a download array after
  `parse_downloads`, with sorted object keys, compact separators, escaped
  non-ASCII characters and zero trailing bytes. An empty array ends this
  discovery step. A clean successful prefix can propose a nonempty additional
  batch at its last step. All preceding declared request outputs in a clean
  setup must be the canonical empty array. Every new reference needs its own
  authorization and integrity evidence within the original allowance.
- A frozen request needs at least one behavioral check. The worker verifies
  the subject bytes, runs each independent stdin case in a fresh copy, and
  compares stdout with the frozen expectation. Declare a source subject in
  `inputs` or a scratch subject as an output of one setup step. Invoke an
  executable subject directly or invoke a frozen launcher with the exact
  subject as its first operand.
- JUnit and lint checks use a separate command with an explicit `subject`
  and frozen launcher. Use an executable protected by `verifier_inputs`, an
  independently verified file under `${INPUTS}`, or a frozen inline
  `helper: {"path": "checks", "text": "..."}` under the read-only
  `${VERIFIERS}` root. A worker-image command or independently verified
  executable can take the frozen launcher as its first operand and the
  subject as its second. Protect existing source suites and harnesses with
  `verifier_inputs`. For an anticipated source or scratch suite, invoke the
  frozen inline verifier so it makes independent assertions. File paths are
  exact and can include spaces.
- Each indirect behavioral case and required report check runs two additional
  controls in isolated fresh copies. The worker removes the exact subject in
  one and supplies a zero-byte file at the same path in the other. A repeated
  passing observation or a control that could not complete holds verification.
  These controls establish that the frozen launcher’s observed result depends
  on the exact subject. Intake still relies on the frozen pre-edit verifier
  to exercise the intended behavior.
- Ordinary evidence checks can also record exact stdout, file or ZIP evidence.
  The Automatic verifier holds required native capture and recognized
  platform-specific package evidence with `platform_unavailable`. Keep the
  applicable requirement in the plan.
- The handoff names generated source files, each with one declared producer.
  The worker observes fresh bytes and the runner verifies the returned bytes
  with `verify_handoff` before making them available to the builder for review.
  Handoff files never establish check results or grant download authority.

## Bind worker observations

The trusted runner constructs `context_document` with the proposed request,
the exact source archive digest, the saved policy digest and the qualified
worker binding. The existing manifest binds that context to the operation,
profile, resource limits and deadline. Its mode selects one generic profile.

| Mode | Profile | Context inputs |
| --- | --- | --- |
| `acquire` | `project-acquire` | A bounded `download_batch` from the proposal, or the exact additional array from a prior offline observation |
| `setup` | `project-setup` | `verified_inputs` from prior authorized acquisition receipts, with zero egress |
| `verify` | `project-verify` | `verified_inputs` for the exact candidate and the frozen checks, with zero egress |

A prior receipt reference has `operation_id` and `receipt_digest`. The runner
and worker resolve references against their trusted operation records. They
check lineage, boot, run, source, policy, original deadline, grant validity
and cumulative resource use. The trusted operation record authorizes each
reference. Verification binds the exact candidate, frozen requirements and
setup receipt, and starts a fresh operation for independent verification.

The authenticated status envelope and its existing receipt digest carry the
following `result.project_setup` observations.

| Field | Contents |
| --- | --- |
| `inputs` | Download URL, staging target, SHA-256, byte count and `provenance_digest` of a trusted provenance record |
| `launches` | Each observed `cwd`, `argv`, `executable_sha256`, `exit_code`, `stdout_sha256` and output file identities |
| `next_downloads` | Null or the last observed producer's `path`, `sha256` and parsed `downloads` bound to its exact file bytes |
| `handoff` | Observed generated files with exact `path`, `sha256` and `size` |

`validate_observation` checks protected status against the trusted manifest,
context and worker identity. It requires confirmed termination and checks the
recorded launches, files and bytes as applicable. An executable launched
directly from the read-only inputs tree must match its staged input digest.
A clean completion requires the version 1 result, complete logs and worker
start and end timestamps within the manifest deadline. Failed and cancelled observations can still be read
when execution never reached a start timestamp. The caller supplies status
only from authenticated worker control or its trusted journal. The receipt
digest provides record integrity within that boundary. The separate
`result.project_verification` receipt binds the frozen checks and offline
replay and records the observed executable, subject, evidence and control
digests. Candidate reports remain project data. Existing platform and visual
requirements still apply.

## Reuse downloads and recover attempts

The worker can reuse immutable bytes from completed acquisition receipts. It
checks the current authorization and independent integrity evidence on each use
and verifies the cached bytes before staging them. If the bytes are stale,
corrupt or unavailable, acquisition must verify a fresh authorized download.
Setup directories, candidate checks and their receipts are recreated for every
run. The cache contains neither writable project state nor agent decisions.

After an interrupted acknowledgement, the runner reconciles the original claim
and operation IDs before it schedules further work. An Automatic environment
hold can open one automatic retry after confirmed termination and before any
delivery intent or result. The current qualified worker and the same runner
profile must grant every missing approved acquisition host or increase the
specific worker ceiling observed in the sealed setup failure. The claim retains
the effective limits and acquisition grants so the controller can compare them
with the current worker. A reduction in either prevents automatic retry.

Polling, a reboot, an image or recipe change alone, a quota reset and model-only
network access leave the hold in place. Ordinary check failures and unavailable
platform or verification evidence have their existing failure or waiting paths.
A compatible held run with older evidence, or one that holds again after its
automatic retry, requires the existing **Retry after changes** action.

## Archived behavior and replacement owners

The previous pipeline froze intake in `factory_lifecycle.py`, prepared a
resolution and probed tools using `automatic_setup.py`, persisted the baseline
through `automatic.py`, and validated candidate plans using
`native_candidate.py`, `native_automatic.py` and `native_validation.py`.
The inventory below records legacy language, tool, filename and version
behavior and its replacement ownership. Use this inventory when reading or
reconciling an archived run.

| Owner | Locations | Legacy behavior |
| --- | --- | --- |
| A2 | `viberr_executor/tool_resolution.py`, `tool_resolution_task.py`, `tool_release.lock`, `tool_maven.lock`, `pyproject.toml` | Registry of Go, Node, Gradle, Corretto, Android and Kotlin names, default releases, exact version grammars, reviewed pins, package targets, publisher routing, Go download JSON and Node checksum parsing, packaged catalogs, and catalog-based environment identity. |
| A2 | `viberr_executor/tool_resolution_npm.py`, `build_packages.py` | npm selector grammar and range resolution, metadata MIME types and paths, tarball URLs, integrity fields, target layout and exact package.json identity. Package extraction includes format-specific tar, ZIP and Debian support and executable target modes. Retain bounded generic extraction if used by the new sandbox. |
| A2 | `viberr_executor/gradle_environment.py`, `tool_resolution_jvm.py`, `tool_resolution_jvm_download.py`, `tool_resolution_jvm_inputs.py` | Gradle version and wrapper selection, Java selectors and Corretto archives, Android SDK support table, generated init script and path substitution, Maven coordinates and published layout, recognized missing dependency diagnostics, Gradle file scanning and POM/Gradle metadata readers, hard-coded repositories and Maven retries. |
| A2 | `viberr_executor/build_plan.py`, `build_downloads.py`, `dynamic_build.py`, `compact_profiles.py`, `slot_network.py`, `viberr_runner/compact_connections.py` | Static package origins and prefix rules, publisher requests and strict transfer behavior, dedicated tool-resolution/setup egress and grants, launch profile names, package miss and setup outcomes. Preserve bounded downloads and isolated execution. Source permissions come from frozen policy, with separate worker profiles for access and offline work. |
| A2 | `viberr_executor/build_task.py`, `automatic_task.py`, `compact_worker.py`, `build_cache.py`, `slots.py` | Node and JVM environment variables, tool layout and launcher paths, JavaScript manifest/bin and executable probes, Gradle wrapper and launcher probes, loader fallback, reserved roots, automatic materialization and caching, JVM-specific context checking and Maven round setup, and artifact classification by hard-coded exit reasons. Keep resource sampling, process cleanup, archive protection and cache integrity checks. |
| A3 | `viberr_runner/factory_roles.py`, `factory_lifecycle.py`, `native_lifecycle.py` | Intake and builder prompts list known releases, publisher tables, npm and JVM commands and lock format rules, native Python launcher, mandatory JUnit and direct-launch examples. Lifecycle branches for tool requests versus committed pins and for cached tool layout. Remove tool coaching, including ordinary builder handoff, while preserving accepted obligations. |
| A3 | `viberr_runner/automatic_setup.py`, `native_automatic.py` | Intake resolves named requests or exact committed pins, selects worker origins, builds scoped tool layout, runs JVM-only preparation rounds and maps missing launcher, release and Maven codes to automatic correction. The correction only permits changing known tool requests. Use redacted observed diagnostics and keep the current repair controls. |
| A4 | `viberr_runner/automatic.py` | Request schemas and parser understand built-in releases and npm; filename, lock suffix and version-selector tables decide which candidate changes invalidate the environment. The runner reads committed `.lock.json`, npm v3 manifests and locks, direct dependency sets and exact integrity, plus explicit Gradle/JVM change cases. Replace fresh routing for freeze, candidate, repair and follow-up while retaining historical receipt validation. |
| A4 | `viberr_executor/build_plan.py`, `automatic_task.py`, `automatic_evidence.py`, `native_render_task.py` | JUnit launcher and entrypoint allowlists for Node, Java, Go-facing tools and pinned runners, native Python image-owned entrypoint and PNG naming, source cleanliness and trusted harness checks, required JUnit counts, Android binary APK and Zepp ZAB-specific artifact readers. Keep the evidence strength and platform obligations while removing tool identity as a prerequisite for general checks. |
| A4 | `viberr_runner/platform_verification.py`, `factory_routing.py`, `native_candidate.py`, `native_review.py` | Android and Zepp manifest, file extension, resource, test-directory and source patterns; framework-specific web/native visual detection; language-dependent known paths and protected review routes. Android and Zepp verification currently infers a pass from platform-specific launch names and Gradle task patterns. Preserve required platform, security and visual review. Retire environment selection and command inference by file or language. |
| A4 | `viberr_runner/native_automatic.py`, `native_validation.py`, `native_candidate.py`, `native_runtime.py`, `native_preflight.py`, `native_contract.py`, `worker_health.py` | Candidate/checkpoint/final verification uses plan and pinned setup identities, includes an explicit refresh for JVM inputs and follows special setup errors. Health and qualification expect the previous profile IDs and catalog environment hash. Route new fixes, repairs and follow-ups through generic setup and verification. Preserve exact candidate commit, approval and journal safeguards. |
| A4 | `runner_control/followup_services.py`, `retained_selection.py`, `retained_fixes.py`, `retained_fix_api.py`, `automatic_recovery.py`, `plan_presentation.py`, `viberr_runner/retained_candidate.py`, `publication_description.py` | Existing initial, retained and follow-up selection, recovery and History inspect the previous profile, receipt, missing inputs, dynamic plan, verification artifacts or supersession. Publication summaries label fixed checks by ecosystem. Keep archived presentation and reconcile active records before switch. New retries require fresh evidence and policy. |
| A4 | `projects/models.py`, `projects/forms.py`, `projects/views.py`, `viberr_runner/policy.py`, `viberr_executor/validation_profile.py`, `integrated_profiles.py`, `integrated_validate.py` | The project form selects Automatic, Viberr or Python 3.12 unittest. An empty project selection inherits runner policy, whose default chooses Viberr. The legacy recipes select fixed Python, test discovery, dependency preparation, Django, lint/type checks and database steps. Retain explicit saved selections and their history, and hold when an installed recipe cannot honor the selection. |
| A4 | `viberr_executor/validation_task.py`, `validation_app.py`, `validation_unittest.py`, `dependency_task.py`, `dependency_artifacts.py`, `dependency_gateway.py`, `slot_builds.py`, `slots.py`, `compact_worker.py`, `viberr_runner/native_validation.py` | Legacy Python validation binds requirements.txt and the worker baseline, fetches packages from named PyPI sources, materializes a virtual environment, defaults to the image's Python application dependencies in some cases, runs Python/Django checks and selects test files by extension, folder and name. This path requires an explicit compatible recipe after cutover. |
| A4 | `work_queue/{decisions,services,tasks}.py`, `projects/{dashboard,views}.py`, `runner_control/{analysis_source,analysis_evidence,issue_filing_evidence,configuration,review_source,triage_source}.py`, `viberr_runner/{native_analysis,analysis_probe,review_contract}.py` | Audit surrounding workflows for implicit fallback. Analysis and issue filing are tied to the stdlib profile and Python source/probe conventions. Review and triage exclude conventional generated and vendor paths or infer fixture/project surfaces. Keep explicitly scoped workflow permissions and prevent them from supplying an Automatic environment. |
| A4 | `Dockerfile`, `viberr_executor/Worker.Dockerfile`, `validation-requirements.*`, `deploy/docker/{checks.sh,dependency_smoke.py,stdlib_validation_smoke.py,trial_builds/}`, `docs/{environment-requests,environment-preparation,jvm-environments,publisher-artifact-resolution,docker-operations,runner-execution-policy}.md` | Worker packaging includes the legacy app and validation toolchain. Acceptance and documentation assume named Node/Go/JVM/Android/Zepp examples, locks, publishers and paths. Remove obsolete runtime recipes and bundled project locks after compatibility work. Keep Viberr's implementation dependencies and isolated fixtures out of project defaults. |

The original schema remains readable on the reviewed images. In particular,
the existing validation profile digest hashes legacy source file bytes. A1
leaves those files and old receipt checks intact. A4 must preserve archived
readback and reconcile in-flight operations with matching images before new
execution. An old plan or receipt never confers a fresh worker grant.

## Saved selections and upgrades

Project and runner settings keep their saved check values and grants. A new
Automatic run requires an explicit project selection. A blank project setting
continues to use the runner's fixed checks for ordinary fixes. A runner-level
Automatic value with a blank project setting yields an unsupported configuration
until the project owner selects checks. A saved fixed selection remains exact.
If the worker lacks its matching profile, coding waits for that profile or a
new explicit selection. Read-only pull request review and issue triage use their
own permissions and never launch the selected check recipe.

Scheduled project analysis uses its existing, explicitly selected Python 3.12
unittest check profile. An Automatic, blank or unsupported project selection
holds analysis at discovery and claim, even when the runner's ordinary fix
profile uses unittest. Analysis issue filing depends on the original qualified
analysis evidence and its separate publication approval.

Repair and retained work require the original frozen checks and verified
source or publication under current grants. When the lineage or verification is missing,
keep the work queued or unavailable with the existing delivery or verification
hold. An Automatic environment retry also requires the project's current
explicit Automatic selection. Changing to a fixed profile cannot resume the
old attempt. When a prior Automatic setup version cannot authorize a new execution,
reconcile any in-flight work with the matching images and preserve its completed
history. Fresh work must freeze the current recipe and proof under current grants.

The populated schema test covers inherited, explicit Automatic, both fixed,
unsupported and unrecognized saved selections, plus saved approvals, runner
policy, project overrides and a legacy receipt. The current History page reads
that receipt after upgrade and after a schema rollback followed by re-upgrade.
To verify recovery, restore a populated backup into a separate project using
the images that match the backup. Verify archived History readback, retained
records and reconciliation of any in-flight operations before enabling new
execution. See [restore into a separate project](docker-operations.md#restore-into-a-separate-project).
