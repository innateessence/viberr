# Current implementation and release status

Vibearr runs four services in Docker. The app and PostgreSQL handle project
configuration, GitHub discovery and the queue. The trusted runner and isolated
worker share one active task slot across issue fixes, incoming PR reviews and
scheduled Python analysis. Reviews and analysis save private reports and offer
separate, default-off GitHub posting options. A human performs every PR merge.
[Runtime architecture](architecture.md), [product overview](product-overview.md).

The shared runner supports priority and turn order across profiles, workflow
model and account selection, independent review, and connection-level allowances.
Dashboard, Activity and Health show recorded contributions and dispatch
diagnostics. See the [shared runner tracker](shared-runner-progress.md) for its
engineering evidence and the [original implementation tracker](implementation-progress.md)
for earlier evidence. The original roadmap's MR 16 criteria include the Projects
overview and a ten-project exercise.

Engineering qualification requires Docker reports bound to the exact source,
images and worker boot. Keep the generated evidence with the revision and
installation that produced it. [Docker checks](docker-operations.md#development-and-ci).

Live acceptance remains pending. Processing defaults to disabled. Keep it disabled
until the actual worker boot and selected provider, account and model pass acceptance.
Release evidence also includes real account renewal, two dependent source tasks
with verified human merges, and designated-repository demonstrations of fork
delivery, private and authorized GitHub reviews, and verified issue filing.
[Release contract](vibearr-mvp.md), [read-only acceptance observer](factory-acceptance.md).

## Design and acceptance plans

The [GeminiCLI plan](geminicli-plan.md) proposes Google AI Plus support,
starting with private pull request reviews. This provider is not yet available.

The [shared runner plan](shared-runner-plan.md) retains the design mockups and
acceptance scenarios from that rollout. The [original roadmap](project-monitoring-plan.md)
retains the earlier workflow milestones.
