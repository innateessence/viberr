# Project setup request and worker evidence

This contract is additive. The current Automatic route and its historical
plans, profiles and receipts still use their original formats. The new request
uses the existing authenticated worker operations once the later changes
register the profiles and switch the route.

## Propose a setup

`parse_request` takes a JSON object with all six top-level fields. This example
uses project-chosen names and two working roots.

```json
{
  "schema_version": 1,
  "inputs": [
    {"path": "desktop project/build.scroll", "sha256": ""},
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
      "argv": ["${TOOLS}/desktop release/tool", "exercise"],
      "evidence": [{"kind": "stdout", "exact": "result 42\n"}]
    },
    {
      "cwd": "device project",
      "argv": ["./check case"],
      "evidence": [{"kind": "junit", "path": "scratch/device results"}]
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
- Checks each require evidence and retain the existing JUnit, lint, file, ZIP
  and native capture formats. An exact, nonblank stdout expectation can describe
  an independent behavioral invocation. File paths are exact and can include
  spaces. Arguments remain opaque to Viberr outside task path substitutions.
  The worker confines resolved paths and command behavior at runtime.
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
and cumulative resource use. A1 validates the references' shape and their
binding to the current operation. The trusted operation record establishes
the reference's authority.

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
A clean completion requires
the version 1 result, complete logs and worker start and end timestamps within
the manifest deadline. Failed and cancelled observations can still be read
when execution never reached a start timestamp. The caller supplies status
only from authenticated worker control or its trusted journal. The receipt
digest provides record integrity within that boundary. A well-formed report
from a candidate remains project data. A4 qualifies independent verification
and requires evidence that the frozen checks actually exercised the intended
behavior. Existing platform and visual requirements still apply.

## Legacy behavior and replacement owners

The current pipeline freezes intake in `factory_lifecycle.py`, prepares a
resolution and probes tools using `automatic_setup.py`, persists the baseline
through `automatic.py`, and validates candidate plans using
`native_candidate.py`, `native_automatic.py` and `native_validation.py`.
Controller follow-up and retained candidate selection reuse the original
baseline. The current language, tool, filename and version behavior is listed
below. The owning change removes the behavior from fresh project automation.
A4 removes the superseded entrypoints after the integrated Docker proof.

| Owner | Locations | Current behavior |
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
