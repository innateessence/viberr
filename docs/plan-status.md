# Current implementation and release status

Vibearr runs four services in Docker. The app and PostgreSQL handle project
configuration, GitHub discovery and the queue. The trusted runner and isolated
worker share one active task slot across issue fixes, incoming PR reviews and
scheduled Python analysis. Reviews and analysis save private reports and offer
separate, default-off GitHub posting options. A human performs every PR merge.
[Runtime architecture](architecture.md), [product overview](product-overview.md).

Engineering qualification requires current Docker reports bound to the source,
images and worker boot. Retain the generated evidence with the revision and
installation that produced it. The tracker records MR checks and reviews as they
finish. The MR 16 criteria cover the Projects overview and a ten-project exercise.
[Docker checks](docker-operations.md#development-and-ci),
[implementation progress](implementation-progress.md), [MR roadmap](project-monitoring-plan.md).

Live acceptance remains pending. Processing defaults to disabled. Keep it disabled
until the actual worker boot and selected provider, account and model pass acceptance.
Release evidence also includes real account renewal, two dependent source tasks
with verified human merges, and designated-repository demonstrations of fork
delivery, private and authorized GitHub reviews, and verified issue filing.
[Release contract](vibearr-mvp.md), [read-only acceptance observer](factory-acceptance.md).

## Next roadmap

The [shared runner and interface plan](shared-runner-plan.md) covers the proposed
Dashboard, browser-managed connections, per-task models and priority selection on
one runner. Its mockups and acceptance scenarios describe future work.
