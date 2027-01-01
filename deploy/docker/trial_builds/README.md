# Disposable project setup trials

Run `bash deploy/docker/checks.sh trial-builds` against a disposable stack.
The job qualifies one worker boot, exercises scoped public acquisition and
transitive input discovery, then installs and verifies exact Git candidates
offline. `project-setup.json` records acquisition, authorization, timeout,
cancellation, storage bounds and cleanup. `trial-builds.json` records two
fresh verification passes per candidate and rejection of stale receipts,
changed or missing verifier inputs, copied output, empty or skipped suites,
and canned behavior. The boundary job runs these regressions with the public
download portion disabled.

`bash deploy/docker/checks.sh trial-rehearsal` exercises the real machine API
and runner lifecycle using a plan-only fixture and controlled responses. It
checks private fixes, retained build outputs, independent review and simulated
publication. The second issue stays blocked after a private fix, an open or
unmerged pull request, and a provider merge report whose commit is absent from
the actual Git base. It becomes ready after the simulated human merge reaches
that base. `trial-rehearsal.json` records the Git-bound transition and the
reconciled claim, model start, push, PR creation and completion responses.
Each selected issue gets one simulated push, PR and delivered completion.
The browser job records desktop and phone views of Queue and History with
keyboard navigation through the prerequisite and verification evidence.

Trial sources and driver scripts are streamed into disposable check containers
from the tools image or the exported candidate. The installed worker does not
use trial files for project setup or verification.

## Independently selected repositories

After the worker image is frozen, independently select two public projects
that fit its approved origins, resource limits and platform qualifications.
Start from a fresh disposable stack with an empty worker project input cache.
Record the actual worker image ID, its setup recipe digest, the empty-cache
observation and the qualified worker boot. Qualify the project roles on this
same boot. Use the same immutable image for both projects.

The operator driver accepts an uncompressed stdin tar with seven regular
files at its root. Put both Git bundles, exact issue texts and controlled
intake responses beside `trial.json`. Each bundle must contain all four
required commits and their objects. Use local Git in Docker to create the
bundles. The driver imports the bundles without checking out or executing the
sources in the runner. The per-bundle limit is 12 MiB and the per-document
limit is 256 KiB.

`trial.json` has the observed `worker_image` (including `sha256:`),
`worker_recipe` (the qualified worker's `project_setup_recipe_digest`), and
a `projects` array with two entries. Each entry has these fields.

| Field | Value |
| --- | --- |
| `bundle` | Name ending in `.bundle` |
| `issue` | Filename containing the full UTF-8 issue text |
| `intake` | JSON filename containing a controlled accepted intake response and its `project_setup` request |
| `base` | Exact unmodified base commit |
| `candidate` | Exact passing candidate commit |
| `changed` | Exact passing candidate commit with changed build inputs |
| `broken` | Exact candidate commit with failing test behavior |
| `allowed_hosts` | Sorted approved public input hosts for this project |
| `broken_failure` | Optional expected worker failure containing `kind` and zero-based `check`. Defaults to `behavior_mismatch` on the first behavioral check. Use `command_failed` for an ordinary suite that exits nonzero. Also supports `no_executed_tests` and `evidence_rejected` for a frozen evidence check. |

The three candidates descend from the pinned base. Their exact Git trees
differ. In both verification passes, each changed candidate must discover and
acquire the same supplemental input from a public URL absent from the original
candidate's acquisition inventory. Its content digest must also be new. The
report links the worker's observed request file and setup receipt to the
acquisition receipt and verified input bytes. Packaging the input must not add Viberr
recipes, locks, prepared environments or runtime configuration to the projects.
Keep the issue and repository bytes unchanged for intake.
Use the ordinary accepted intake fields in the response, including `verdict`,
`scope`, `criteria`, `rationale`, `risk`, `surfaces`, `questions` and the
proposed `project_setup`. The runner supplies the approved download origins
and resource limits to that intake.
JUnit and lint plans name their exact suite subject and a separate frozen
verifier or an intake-owned helper. A passing ordinary check must stop
passing when the worker withholds or replaces the declared suite.

Use the same fixture transfer as `copy_trial_fixture` in the checks
script to place the drivers under `/tmp/trial-builds` in the disposable
runner. Invoke the driver on that running qualified stack.

```sh
docker compose exec -T --user 10001:10001 \
  -e VIBERR_DISPOSABLE_ACCEPTANCE=1 \
  -e VIBERR_MEDIATION_URL=http://127.0.0.1:8792 \
  runner python -I /tmp/trial-builds/external_project_trial.py \
  < trial.tar > repository-trial.json
```

The driver validates the issue and pinned source through the runner's intake
prompt and provider-response parser. It verifies public acquisition and real
offline setup and checks against each exact tree. It requires the broken
candidate's protected failed-check evidence. It reports controlled responses
and leaves agent discovery unverified. Publication and a live blind intake
require separate authorization.
