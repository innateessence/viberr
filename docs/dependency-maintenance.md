# Dependency maintenance

The repository maintainers own dependency proposals and alert triage. A maintainer
reviews each proposal and assigns an application, container or CI reviewer when
the update affects their area. Dependabot checks weekly and groups routine
updates by ecosystem. [Update configuration](../.github/dependabot.yml).

| Proposal | Maintainer review |
| --- | --- |
| Python | Review the direct pins in `requirements.in`, `requirements-dev.in` and `viberr_executor/validation-requirements.in` and their generated locks. Regenerate all three locks with the [Docker regeneration procedure](docker-operations.md#python-dependency-pins) and inspect the resulting changes across layers. |
| Docker and Compose | Keep every external base or service image pinned to a registry digest. Check both supported architectures. Keep the Python 3.12 base aligned in the root and backup Dockerfiles and the PostgreSQL 17 digest aligned between Compose and the backup Dockerfile. The browser image installs the Playwright driver version recorded in its pinned base. The worker installs its own matching Chromium browser. |
| GitHub Actions | Match each new full commit SHA to the upstream release and review the action changes. Check both workflows for repeated pins, read-only permissions and credential persistence. |

If a Python proposal changes a direct pin without a usable lock change, carry
the reviewed input changes onto a maintainer branch and run the Docker
regeneration procedure there. For a transitive proposal, retain the reviewed exact
lock entry and run the offline closure check across all affected scopes. Keep
the original proposal linked in the maintainer PR. If an image proposal spans
Docker and Compose, use the same maintainer PR approach to validate the
coordinated pins together.

The **Four-container checks** workflow starts with **Check Python locks**.
Inspect its build output for dependency conflicts before retrying any job.
Reproduce it with `docker build --progress=plain --target tools-wheels .`.
For tool upgrades, check both the repository and worker configurations. Keep
the Ruff rule selection aligned in `pyproject.toml` and
`viberr_executor/validation_ruff.toml`. Review formatter changes with the
proposed Black release before merging a major upgrade.

Require
**Run test.sh**, **Validate candidate**, **Qualify OCI executor**, and
**Check native Codex image** on the exact proposed revision before human approval
and merge. The candidate job exercises the browser and backup images. To
reproduce relevant checks locally, use the disposable Docker
commands in [Development and CI](docker-operations.md#development-and-ci).
The separate deployment-boundary workflow uses manual dispatch against a live
installation.

If Viberr monitors this repository, keep its **Review PRs** switch off. The
private review path can otherwise start a provider session for open proposals.
[GitHub work selection](github-work-selection.md#incoming-pull-requests).

## GitHub settings and alert triage

A repository administrator enables the dependency graph and Dependabot alerts
under **Settings → Security and quality → Advanced Security** and verifies
Dependabot version updates after the config reaches the default branch. Enable
Dependabot security updates there if the repository should receive advisory fix
PRs in addition to alerts. Verify that the main branch rules require human
approval and all four checks. Keep automatic merging and any AI remediation that
opens provider sessions disabled. [Dependabot alert setup](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/secure-your-dependencies/configure-dependabot-alerts).

After rollout, open **Insights → Dependency graph → Dependabot** and inspect
**Recent update jobs** for each ecosystem. Confirm that each first proposal
received the four required check results.
[Dependabot update logs](https://docs.github.com/en/code-security/how-tos/view-and-interpret-data/view-dependabot-logs).

Maintainers with write, maintain, or admin access use the repository's **Watch**
menu to subscribe to **Security alerts** and enable their preferred delivery
channel in personal notification settings. On initial rollout, open
**Security and quality → Dependabot** to review the existing backlog.
[Security notification settings](https://docs.github.com/en/subscriptions-and-notifications/how-tos/managing-security-notifications).

When an alert arrives, a maintainer opens the advisory, checks the affected
manifest and installed version, and prioritizes by severity, exposure and the
affected runtime. Record the advisory, affected image or tool, owner and
remediation in the alert or a private tracking issue. Review the linked fix PR
or open a maintainer PR with the smallest compatible fix. Check the rebuilt
image or installed dependency before resolving the alert. For an inapplicable
alert, document the evidence and rationale when dismissing it. Review the
Dependabot update logs when alerts or proposals appear stalled.
[Dependabot alert review](https://docs.github.com/en/code-security/how-tos/manage-security-alerts/manage-dependabot-alerts/view-dependabot-alerts).

## Manual pins

During weekly review, repository maintainers also check vendor release and
security advisories for Codex (including its separate code-mode host archive),
Claude Code, OpenCode and GeminiCLI. Update each release reference and matching
per-architecture checksums together in
[install_agents.py](../deploy/docker/install_agents.py) or
[install_geminicli.py](../deploy/docker/install_geminicli.py). Verify checksums
against the corresponding upstream release or registry metadata and record the
source with the proposed change. Run the model-free image builds and offline
provider checks. Use the
[GeminiCLI qualification image build](geminicli-login-qualification.md) to
exercise the GeminiCLI version and offline CLI interfaces.

Review upstream advisories for SHA-pinned Actions, base images, OS packages and
packages pinned in Dockerfile install commands. GitHub's alert coverage for
Actions is limited to semantic version references. For a pin the updater
misses, open a maintainer PR with the upstream version, the full SHA or digest
where applicable, and the same validation evidence.
[GitHub alert coverage](https://docs.github.com/en/code-security/concepts/supply-chain-security/dependabot-alerts#limitations).
