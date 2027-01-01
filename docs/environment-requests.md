# Automatic project setup requests

Automatic intake inspects the pinned checkout and issue with the isolated
`project_source` data tools. The intake agent proposes working directories,
argument arrays, inputs and meaningful checks from the project itself. Its
`project_setup` request can leave input hashes empty for the runner to bind
against the base. Paths absent on a plan-only base become required inputs on
the first candidate. The base setup confirms readiness to attempt the work.

Project model sessions require the current worker's filesystem qualification
and the qualification for the selected provider. The data tools list files,
read bounded file ranges and search source text. A build role can also make
edits guarded by the current file digest. A qualified visual reviewer can
read verified captures. Tool availability is pinned for each role in the
claim.

## Setup and required checks

Acquisition uses approved public URL prefixes, a temporary runner grant and
integrity evidence from the publisher. Cache reuse requires the same current
grant, publisher evidence and verified bytes. Offline setup reads verified
raw files through `${INPUTS}`, installs into `${TOOLS}` and uses disposable
`${SOURCE}` and `${SCRATCH}` directories.
To discover more inputs, a setup step can write a declared scratch output as a
canonical JSON batch of download references, or `[]` when complete. The
runner uses the original policy, deadline and operation allowance for
successive batches and retains each worker receipt.

At least one check must run a real project subject with two to eight distinct,
bounded input and expected output pairs. Each case runs independently. A
behavioral check places the subject in `behavior.subject` and can invoke it
directly. A JUnit or lint check places the suite in the check's `subject`
field and records the fresh report separately in `evidence`. Declare each
source subject in `inputs` and each scratch subject as an output of one
setup step.

A report check or indirect behavioral check passes the exact subject as the
argument immediately after a frozen verifier. The verifier can be a declared
source file, a verified raw download under `${INPUTS}`, or a check's private
`helper` with relative `path` and literal `text` under `${VERIFIERS}`. A
worker-image or verified raw interpreter can precede the verifier. Declare
existing verifier files and report suites in `verifier_inputs` and `inputs`
to freeze their bytes and
execution modes on the base. A new or scratch suite must be checked by an
invoked private helper that exercises the subject, owns the assertions and
writes the report. The worker repeats indirect checks with the subject
missing and with an inert replacement at the same path. A passing result
must depend on the real subject. Additional
structured outputs, visual checks and platform evidence remain required
when applicable.

An accepted intake freezes the complete checks and their private expected
results. The builder receives the required paths, paths expected on the
candidate, protected verifier paths and check count. The worker can expose
declared, authenticated setup handoff files in the read-only `handoff` file
tree. The builder reviews those files as untrusted source.

For each verification pass, the runner binds mutable inputs to the exact
committed candidate and starts setup with newly acquired inputs. Changed
verifiers and missing required inputs block that candidate. Candidate and
independent verification run in separate clean operations. Their protected
receipts bind the frozen checks and exact candidate, including the behavior
case results and other required evidence.

## Correction and replay

A conclusive authenticated offline command failure can use one existing
repair allowance for a setup correction. The prompt receives the original
intake and bounded redacted diagnostics. The correction preserves the
original input declarations, checks, evidence and intake criteria. The
runner rechecks authority, maintenance drain and remaining operation
allowance immediately before another model starts. An uncertain worker
operation keeps its original ID. A policy or integrity hold ends correction
admission.

The controller receives compact evidence bound to authenticated receipts.
The runner rechecks the original receipt before dispatch. Command arguments,
helper source, logs and expected behavior remain in protected data.
Correction evidence that exceeds 48 KiB holds before another model starts.

New claims pin the installed Automatic recipe and isolated profiles. Retained
work and follow-ups require the original private baseline in the runner
journal. Missing baseline data or an obsolete recipe holds new work.
The runner removes the private baseline after the controller confirms the
original run's document purge. An active follow-up or retained replay keeps
that baseline protected.
Previously recorded check documents and receipts remain available in history.
Public Automatic work requires qualified factory review before intake can
start. A private issue can use intake-only roles and complete both check
passes. Release still requires independent review.
