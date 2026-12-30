# Automatic project setup requests

Initial intake reads the pinned checkout. It chooses commands, versions, inputs,
working directories and meaningful checks from the repository and issue. Its
`project_setup` proposal binds ordinary argument arrays and relative paths to the
exact source. Empty input hashes let the runner bind files that already exist.
Files that are missing on a plan-only base become requirements for the first
candidate. A successful setup probe on the base never establishes a check pass.

The downloader needs approved public references and independent integrity
evidence. Offline setup can read verified raw files through `${INPUTS}`, install
into `${TOOLS}`, and use disposable `${SOURCE}` and `${SCRATCH}` directories.
To discover more inputs, a setup step can write a declared scratch output as a
canonical JSON batch of download references, or `[]` when complete. The runner authorizes each batch
under the original policy and restarts setup with the accumulated inputs. It
uses a single deadline and preserves worker receipts for every operation.

Setup may hand declared generated source files to the builder. The worker stages
only the authenticated files at `/input/project-setup` under their
repository-relative paths. The builder reviews those files as untrusted source.
Independent candidate verification binds the required bytes against the final
committed tree.

An authenticated offline command failure can use one existing repair allowance
for a correction. The prompt carries the original intake and bounded redacted
worker diagnostics. The correction preserves the input declarations, checks,
evidence and intake criteria while revising acquisition or setup. The runner
rechecks authority and ordinary processing controls immediately before model
start. A policy or integrity blocker holds the run. An uncertain operation keeps
its original ID and cannot authorize another model action.

The correction carries the worker's sealed request and policy digests. The
controller receives a fixed projection bound to the original worker receipt.
The runner rechecks the full receipt before dispatch. Command arguments, file
inventories, helper source, and diagnostic logs stay out of controller evidence.
Correction evidence exceeding 48 KiB holds the run before another model starts.
Maintenance drain blocks new intake and correction prompts while allowing
owned operations to finish. A run also holds if its cumulative worker
operation allowance is exhausted before correction can start.
