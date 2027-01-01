# Automatic environment preparation

Select **Automatic** under **Projects → Advanced settings → Checks** for an
issue fix. Intake reads the pinned repository, project instructions, CI, tests
and issue. It chooses ordinary setup commands, the required public inputs and
meaningful checks. A repository with only a plan can prove setup readiness and
record the files and tests the first candidate must supply. The same worker
runs the chosen commands for each project. The run's permissions, time and
resource limits apply to setup and verification.

## Acquisition, setup and verification

1. The trusted downloader receives a short-lived runner grant for approved
   public HTTPS origins and paths. A host must be allowed by both the project's
   execution policy and the registered worker. The downloader checks the exact
   path and independent publisher integrity evidence for each input. New
   sources require operator authorization even when named in the repository
   or issue. The grant permits public reads and blocks uploads, private
   destinations and redirects.
2. Offline setup stages verified bytes read-only and runs the chosen setup
   commands in fresh, bounded scratch space. These commands have no model
   credentials, network or control API access. Setup can request another batch
   through the same downloader. All batches share the attempt's deadline and
   cumulative byte, storage and operation limits. A conclusive setup failure
   can use one available repair allowance for correction. Model sessions use
   private, scoped tools to inspect or edit source separately from project
   execution.
3. The runner freezes working setup, verifier inputs and mandatory checks before
   edits. The worker reconstructs setup from each exact candidate and repeats
   the checks in a fresh independent operation on the same commit. It records
   what ran and verifies required behavior and fresh outputs. A successful exit
   code or a candidate-written report alone cannot establish a pass. Required
   review, platform and visual gates still apply.
4. The worker confirms termination and discards writable setup and check state.
   A warm run can reuse verified download bytes after checking current source
   authority, published integrity evidence and the cached bytes again. Every
   run reconstructs its writable environment and obtains fresh proof.

Read the hold in **Queue** and open **Automatic checks** in **History** for
observed setup and verification. [Queue and History](docker-operations.md#queue-readiness),
[project setup contract](project-setup-contract.md).

## Disposable acceptance

Run `bash deploy/docker/checks.sh trial-builds` on the disposable qualified
stack to exercise setup and independent verification. The result files
`project-setup.json` and `trial-builds.json` cover controlled project setup,
dependency discovery, generated handoff, verification and rejection cases.
These fixtures exercise the worker and protocol. Live discovery remains
unverified pending a separately authorized blind trial on independently selected
projects. Mobile and other visual requirements need their own qualified
evidence. [Unfamiliar project test](automatic-environments-plan.md#unfamiliar-project-test),
[review routing](factory-routing.md#platform-and-visual-evidence).

## Archived environment preparation

Earlier Automatic runs used named tool requests or committed exact package
pins, a separate materialization operation and a tool-specific launcher
probe. The
[archived preparation documentation](https://github.com/innateessence/viberr/blob/f981e7585af3/docs/environment-preparation.md)
describes that receipt lineage. Reconcile existing active operations with
matching images. The archived setup path cannot authorize new execution.
