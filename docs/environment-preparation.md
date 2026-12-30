# Automatic environment preparation

Select **Automatic** in the project's Checks settings. A new Automatic claim
freezes the registered project setup version and the qualified worker recipe.
The agent reads the exact repository snapshot and task, proposes the inputs
and ordinary commands it needs, and establishes the required checks before
the builder edits source. A plan-only repository can start with setup probes
and anticipated files. The candidate must supply those files before checks run.

## Acquisition, setup and verification

1. The authenticated `project-acquire` operation obtains permitted public
   inputs and verifies their bytes and [published integrity evidence](publisher-artifact-resolution.md).
   It receives a temporary, narrowed grant. Each additional offline-generated
   batch needs the same authorization and shares the original allowance.
2. The `project-setup` operation stages verified bytes read-only under
   `${INPUTS}` and runs the proposed commands under the task UID. Project
   processes have no network, credentials or control API access. The worker
   observes actual executables, exit codes, stdout digests and declared
   outputs. The builder can review and use declared generated source files
   supplied from the same run. These files enter Git through the usual
   candidate review.
3. Setup is reconstructed against each exact candidate archive.
   `project-verify` binds the frozen checks, current candidate and prior
   acquisition and setup receipts. Candidate checks and independent
   verification run with separate operation IDs and fresh writable state.
   Behavioral checks invoke the bound subject in separate processes for
   distinct inputs and compare the observed output with supervisor-held
   expectations. Required suites and platform, visual and review gates
   still apply.

Transfer, workspace, log, deadline and operation limits apply across the
attempt. The worker confirms process termination and discards writable
state. Missing permission, unavailable integrity evidence, failed commands
or incomplete verification can hold the task. An Automatic retry requires the
current project selection and an eligible prior attempt. An existing
Automatic attempt cannot resume as a fixed check after a project edit.

See the [project setup contract](project-setup-contract.md) for the request,
receipt and historical compatibility details.

## Disposable acceptance

Run `bash deploy/docker/checks.sh trial-builds` on the disposable qualified
stack to exercise setup and independent verification. The result files
`project-setup.json` and `trial-builds.json` cover controlled project setup,
dependency discovery, generated handoff, verification and rejection cases.
These fixtures exercise the worker and protocol. Live discovery on
independently selected projects is a separate qualification described in the
[Automatic environments plan](automatic-environments-plan.md#unfamiliar-project-test).

## Archived environment preparation

Earlier Automatic runs used named tool requests or committed exact package
pins, a separate materialization operation and a tool-specific launcher
probe. The
[archived preparation documentation](https://github.com/innateessence/viberr/blob/f981e7585af3/docs/environment-preparation.md)
describes that receipt lineage. Reconcile existing active operations with
matching images. The archived setup path cannot authorize new execution.
