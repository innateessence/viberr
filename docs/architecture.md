# Four-container runtime

Viberr has four persistent services: `app`, `postgres`, `runner` and `worker`.
The app supervises Django and three independent schedulers for GitHub discovery
and base-branch scans, publication observations, and login cleanup.
PostgreSQL owns application data and durable work claims. Each scheduler
executes one pass at a time and waits for its old process group to stop before
restarting. Gunicorn failure exits the app container. Docker checks web and
database readiness through `/health/` independently of scheduler progress.
The trusted runner owns the controller journal, execution scheduling, publication
credentials, subscription logins and scoped network mediation. One worker sequences
setup, coding and reviewer roles, validation and disposable test database,
application and browser processes.

Issue assessments, fixes, incoming PR reviews and project analysis share the same
queue and active task slot. The app builds Dashboard and Projects from saved
discovery, queue and run records. Private PR reviews and analysis use pinned,
read-only source. The trusted runner handles eligible GitHub posts when the
project authorizes them. It uses the credential selected for publication, which
can also be selected for discovery and source reads.
[Runner credential boundary](runner-credentials.md).

Project discovery follows monitoring and workflow switches. A claim additionally
requires a processing mode and an approved profile bound to the current runner
identity. The app offers exact queue items in queue order and eligible profiles
in turn order. [Queue decisions](../work_queue/decisions.py) evaluate eligibility,
dependencies and ordering. [Queue services](../work_queue/services.py) own the
claim transaction and recheck eligibility using the same branch selection as
the preview. Reviews and analysis do not receive a work branch. Each profile
resolves a connection and model for fixes, incoming
PR reviews and project analysis. A task can run only if its route is enabled.
Factory fixes need both the fixes route and an approved review route. Intake,
specification and build use the fixes connection. Reviewers and the decision
role use the review connection in fresh read-only sessions. The runner checks
schedule, worker qualification and allowance for all accounts the item needs.
An eligible subscription in either window’s drain takes precedence for that item.
PostgreSQL commits the claim and ordinary or drain turn together. A new claim
pins the profile, connection versions, role models and GitHub read purpose
across reordering and restart. Pending or uncertain authentication holds the
active slot until the runner can verify
its disposition. The runner rechecks the exact item, profile, grant and
schedule before starting or resuming an authentication probe. The app checks
the pinned source recipient before protected actions.

Issue assessment reserves the slot while the issue remains queued. It uses the
fixes connection and intake model, charges model usage and leaves the ordinary
claim turn available. The app pins repository and issue identity, source revision
and assessment version. The runner journals the read-only operation and recovers
its result on restart. The worker receives bounded issue data without a work
branch. Before saving the result, the app verifies current authority and ownership.
The queue combines validated inferred prerequisites with explicit directives and
uses verified merge records to decide readiness. Candidate selection, locked fix
claims and source refresh all check readiness before implementation.

GitHub publication requires an approved credential for that purpose and
explicit project permission for the particular write. Read-only reconciliation
retains the original registered effect and author.
When trusted GitHub source reads or delivered PR observation verify a transfer
of the same upstream repository, the app clears approvals and rejects source
and grants tied to the previous owner. A partial read leaves the owner
unverified until discovery checks both the canonical URL and owner. A later
transfer back still requires fresh confirmation.

Runtime services receive no Docker daemon, host namespaces or host checkout/home
mounts. Images are immutable, root filesystems are read-only, and writable state
uses private named volumes or bounded tmpfs. Production database and application
credentials are absent from runner/worker task environments.

The worker control API and mediation administration require distinct private
tokens. Candidate code runs with an unprivileged task UID, empty capabilities,
no-new-privileges and bounded CPU, memory, PID, workspace and log limits. Candidate
applications use a separate restricted UID. They cannot access runner journals,
persistent logins, production networks, trusted tools or worker control state.
Only scoped phase mediation is reachable; direct network and metadata access are
denied. Repository content and issue text cannot add permissions.

The worker exposes editable source at `/work` and gives each operation separate
dependency, build and validation directories on the same bounded tmpfs. It
recreates task storage after process termination and on worker startup. The
worker exports the source tree with its existing 32 MiB limit and rejects links
and special files. The trusted runner stages the verified files and executable
bits directly into Git. New source ignored by the base or candidate rules
blocks the import. Tracked changes and their exact bytes remain visible to
review. Each fixed command-line validation check runs in a disposable copy of
the exact commit. The original source remains read-only. The worker verifies
the original files and their executable bits in the copy after the check, so
relative build outputs and subprocess caches stay outside the source export.

With **Automatic** checks, read-only intake inspects the pinned source, CI,
tests and issue to choose setup commands, inputs and checks. A plan-only base
can prove the setup is usable and record the files and tests its first candidate
must add. Viberr freezes the required checks and verifier inputs before edits.
Each project uses the same worker with the commands and paths that intake
selects. See [environment preparation](environment-preparation.md).

A trusted downloader uses a short-lived runner grant for bounded reads from
approved public HTTPS origins and paths. It checks publisher provenance and
integrity for each input. Setup helpers, installers and check processes operate
offline with read-only inputs and fresh writable storage. Model sessions use
scoped source tools and the selected provider credential. Project commands run
in separate operations without that credential or access to the control API.

The runner imports each builder export as a local Git checkpoint. It reconstructs
setup from the exact committed tree and revalidates the input bindings. Fresh
independent verification repeats the frozen checks on that commit in a separate
operation. Repairs and eligible follow-ups preserve the existing obligations
and their verifier inputs. The worker seals observed evidence for checks and
confirms process termination. The runner requires that evidence and any required
review and visual proof before completion or publication. Existing platform
requirements can hold delivery. [Review routing and platform evidence](factory-routing.md#platform-and-visual-evidence).

The cache holds immutable verified downloads. Cold and warm setup both require
current source authorization, publisher proof and matching bytes. Each operation
receives new writable directories. [Automatic environment hold recovery](runner-recovery.md#automatic-environment-holds).

Account login is explicit operator activity. The app binds browser login requests
to one saved connection, version, browser session and the enrolled runner. The
runner's existing internal mediation listener authenticates those requests with
a separate key derived from the runner token and enrolled controller proof.
The execution lease blocks account changes during work and keeps the selected
provider CLI's challenge and staged login private until authority is confirmed.
Known authentication files persist in private per-provider/per-credential
directories. The app approves one connection for each verified subscription
before a browser login can commit. It stores the private account fingerprint.
The runner keeps refill history for each window of each verified subscription
in its journal. Tasks receive only a
selected ephemeral login copy. Subscription renewal is retained only after
confirmed task termination. OpenCode's external Ollama endpoint/model is explicit
configuration; redirects, metadata targets, arbitrary hosts and model-management
requests are denied.

Each verified subscription owns its usage and refill history. A profile’s
reusable reserve and drain assignments supply thresholds for those readings.
The runner checks the accounts
needed by the selected workflow before a claim, authentication probe or prompt.
Its private journal retains the subscription binding and refill history across
restarts. Dashboard and Activity read saved reports with local connection
references, profile revisions and allowance windows.

The claim transaction freezes the selected profile name, candidate position and
turn information before it advances the cursor. The saved configuration pins
each model and connection, including the review connection for an independent
factory role. The runner can report a bounded factory role with its current
stage. Retained role artifacts can confirm which role returned a result.
Dashboard, Activity, History and Health display this evidence after redaction.
Activity and Health combine current schedules and project approvals with saved
account readings, and identify which readings expired or became stale after a
configuration change. Eligibility displays summarize a bounded set of queued
workflows. The supervisor still makes each claim from the current queue and
rechecks the selected accounts, authorization and worker qualification.

Qualification binds actual source, immutable images, private execution instance,
current worker boot, registered profiles and runtime limits. Real probes cover
trusted-state and network denial, task UID/capabilities, descendant cleanup,
phase/database reset, interrupted-operation recovery, deadlines, pause/resume,
PID and memory pressure, bounded logs and authenticated control. Restarting a
worker invalidates its proof. Authentication files or a CLI version do not prove
a working selected account/model.

Trusted candidate validation uses fresh snapshots and authenticated worker
evidence. The native lifecycle checks ownership and source authority before dispatching
candidate import and validation under the workspace lock. On restart it resumes
the saved phase with the original operation identities and deadline. An
ordinary repair starts a new attempt only after failed validation has a
termination receipt.
Visual review requires actual source-bound browser captures. Delivery checks
source/export digests, protected receipts, checks, reviews and repository identity
before publishing a PR. A human reviews and merges it.

Private fixes use the same committed-candidate, validation and required-review
checks with a frozen private intent. The supervisor uses the source-read
credential for checkout and keeps the exact candidate local. It saves a
bounded, credential-redacted text preview under the existing document retention
policy. The app records private completion only after matching the current
claim, context, candidate, checks and termination receipts.

All tests, migration, qualification, packaging, browser and recovery processes
also run in Docker. Maintenance jobs are temporary and do not add persistent
services. See [operations](docker-operations.md), [execution policy](runner-execution-policy.md),
[recovery](runner-recovery.md), [factory execution](factory-execution.md) and
[release acceptance](plan.md#release-acceptance).
