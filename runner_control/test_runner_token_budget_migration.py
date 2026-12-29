from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


class RunnerTokenBudgetMigrationTests(TransactionTestCase):
    before = [
        ("credentials", "0005_subscription_budgets"),
        ("projects", "0015_project_build_outputs"),
        ("runner_control", "0011_run_build_output"),
    ]
    after = [
        ("projects", "0015_project_build_outputs"),
        ("runner_control", "0013_remove_combined_token_budget"),
    ]

    def setUp(self):
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(self.before)
        self.old = executor.loader.project_state(self.before).apps
        self.old.get_model("runner_control", "RunnerSchedule").objects.get_or_create(
            pk=1, defaults={"name": "Always on"}
        )

    def upgrade(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        return executor.loader.project_state(self.after).apps

    def budget(self, name, **fields):
        return self.old.get_model("runner_control", "TokenBudget").objects.create(
            name=name, **fields
        )

    def subscription(self, name, budget=None, *, provider="codex", **fields):
        return self.old.get_model("credentials", "Credential").objects.create(
            name=name,
            provider=provider,
            kind="login",
            token_budget=budget,
            encrypted_payload="retained-encrypted-secret",
            **fields,
        )

    def profile(self, name, subscription, **fields):
        return self.old.get_model("runner_control", "RunnerSettings").objects.create(
            name=name,
            implementation_backend=subscription.provider,
            implementation_credential=subscription,
            **fields,
        )

    def choices(self, profile):
        return set(
            profile.token_budgets.values_list(
                "window", "kind", "remaining_percent", "before_reset_minutes"
            )
        )

    def test_shared_account_preserves_policies_account_authority_and_refill_evidence(
        self,
    ):
        budget = self.budget("Production reserve", five_hour_remaining_percent=15)
        subscription = self.subscription("Shared Codex", budget)
        identity = self.old.get_model(
            "runner_control", "RunnerIdentity"
        ).objects.create(
            name="original-machine",
            ordinary_turn={"remaining": 1},
            drain_turn={"remaining": 2},
        )
        login = self.old.get_model("credentials", "SubscriptionLogin").objects.create(
            credential_id=subscription.pk,
            provider="codex",
            account="a" * 64,
            account_owner=True,
            available=True,
            runner_id=identity.pk,
            version=3,
        )
        duplicate_alias = self.subscription("Unowned Codex alias", budget)
        self.old.get_model("credentials", "SubscriptionLogin").objects.create(
            credential_id=duplicate_alias.pk, provider="codex", account=login.account
        )
        report = {
            "readings": [
                {
                    "credential_id": subscription.pk,
                    "windows": [{"window_id": "weekly", "remaining_percent": 20}],
                    "weekly_drain": {
                        "active": False,
                        "suppressed_until": "2026-12-31T15:00:00+00:00",
                    },
                }
            ]
        }
        self.old.get_model("runner_control", "RunnerGateEvidence").objects.create(
            runner_id=identity.pk, report=report, checked_at=timezone.now()
        )
        first = self.profile(
            "First runner", subscription, identity=identity, enabled=True, paused=True
        )
        second = self.profile("Second runner", subscription)

        migrated = self.upgrade()
        profiles = migrated.get_model("runner_control", "RunnerSettings").objects
        saved = profiles.get(pk=first.pk)
        other = profiles.get(pk=second.pk)
        self.assertTrue(saved.enabled)
        self.assertTrue(saved.paused)
        self.assertFalse(saved.budget_conflict)
        self.assertFalse(other.budget_conflict)
        self.assertEqual(
            self.choices(saved),
            {
                ("weekly", "reserve", 40, 0),
                ("five_hour", "reserve", 15, 0),
                ("weekly", "drain", 5, 1440),
            },
        )
        self.assertEqual(
            list(saved.token_budgets.all()), list(other.token_budgets.all())
        )
        self.assertTrue(
            all(
                entry.name.startswith(budget.name)
                for entry in saved.token_budgets.all()
            )
        )
        self.assertEqual(saved.implementation_credential_id, subscription.pk)
        self.assertEqual(other.implementation_credential_id, subscription.pk)
        self.assertEqual(saved.identity_id, identity.pk)
        self.assertEqual(saved.identity.ordinary_turn, identity.ordinary_turn)
        self.assertEqual(saved.identity.drain_turn, identity.drain_turn)
        credentials = migrated.get_model("credentials", "Credential").objects
        self.assertEqual(
            credentials.get(pk=subscription.pk).encrypted_payload,
            subscription.encrypted_payload,
        )
        logins = migrated.get_model("credentials", "SubscriptionLogin").objects
        after = logins.get(pk=login.pk)
        self.assertEqual(
            (
                after.account,
                after.account_owner,
                after.available,
                after.runner_id,
                after.version,
            ),
            (login.account, True, True, identity.pk, 3),
        )
        alias = logins.get(pk=duplicate_alias.pk)
        self.assertEqual(alias.account, login.account)
        self.assertFalse(alias.account_owner)
        evidence = migrated.get_model(
            "runner_control", "RunnerGateEvidence"
        ).objects.get(runner_id=identity.pk)
        self.assertEqual(evidence.report, report)

    def test_equivalent_policies_on_different_routes_keep_named_entries(self):
        first = self.budget("x" * 99 + "a", drain_at_hours=0)
        second = self.budget(
            "x" * 99 + "b", drain_at_hours=0, drain_remaining_percent=70
        )
        codex = self.subscription("Codex", first)
        claude = self.subscription("Claude", second, provider="claude")
        profile = self.profile(
            "Two providers", codex, review_mode="explicit", review_credential=claude
        )

        migrated = self.upgrade()
        saved = migrated.get_model("runner_control", "RunnerSettings").objects.get(
            pk=profile.pk
        )
        self.assertFalse(saved.budget_conflict)
        self.assertEqual(
            self.choices(saved),
            {("weekly", "reserve", 40, 0), ("five_hour", "reserve", 0, 0)},
        )
        entries = migrated.get_model("runner_control", "TokenBudgetEntry").objects
        self.assertEqual(entries.count(), 4)
        self.assertTrue(
            all(len(name) == 100 for name in entries.values_list("name", flat=True))
        )

    def test_conflicting_effective_routes_and_existing_holds_keep_profiles_held(self):
        budget = self.budget("Weekly reserve")
        budgeted = self.subscription("Budgeted Codex", budget)
        unbudgeted = self.subscription("Unbudgeted Claude", provider="claude")
        held = self.subscription(
            "Held Claude login", budget, provider="claude", budget_conflict=True
        )
        invalid = self.subscription(
            "Invalid policy", self.budget("Out of range", drain_at_hours=168)
        )
        fix_review = self.profile(
            "Incompatible review",
            budgeted,
            review_mode="explicit",
            review_credential=unbudgeted,
        )
        fix_analysis = self.profile(
            "Incompatible analysis",
            budgeted,
            analysis_mode="explicit",
            analysis_credential=unbudgeted,
        )
        previously_held = self.profile("Previously held", held)
        malformed = self.profile("Malformed legacy policy", invalid)
        safe = self.profile(
            "Disabled analysis",
            budgeted,
            analysis_mode="disabled",
            analysis_credential=unbudgeted,
        )
        local = self.old.get_model("credentials", "Credential").objects.create(
            name="Local connection",
            provider="opencode",
            kind="connection",
            token_budget=budget,
        )
        local_runner = self.profile("Local runner", local)
        review_only = self.profile(
            "Explicit review only",
            unbudgeted,
            implementation_enabled=False,
            review_mode="explicit",
            review_credential=budgeted,
        )

        migrated = self.upgrade()
        profiles = migrated.get_model("runner_control", "RunnerSettings").objects
        for profile in (fix_review, fix_analysis, previously_held, malformed):
            with self.subTest(profile=profile.name):
                saved = profiles.get(pk=profile.pk)
                self.assertTrue(saved.budget_conflict)
                self.assertFalse(saved.token_budgets.exists())
        self.assertEqual(
            profiles.get(pk=fix_review.pk).budget_conflict_details,
            [
                {
                    "connection_id": budgeted.pk,
                    "limits": [40, 0, 1440, 5],
                    "prior_conflict": False,
                },
                {
                    "connection_id": unbudgeted.pk,
                    "limits": [0, 0, 0, 0],
                    "prior_conflict": False,
                },
            ],
        )
        self.assertEqual(
            profiles.get(pk=previously_held.pk).budget_conflict_details,
            [
                {
                    "connection_id": held.pk,
                    "limits": [40, 0, 1440, 5],
                    "prior_conflict": True,
                }
            ],
        )
        self.assertEqual(
            profiles.get(pk=malformed.pk).budget_conflict_details,
            [{"connection_id": invalid.pk, "limits": None, "prior_conflict": False}],
        )
        for profile in (safe, review_only):
            with self.subTest(profile=profile.name):
                saved = profiles.get(pk=profile.pk)
                self.assertFalse(saved.budget_conflict)
                self.assertEqual(saved.budget_conflict_details, [])
                self.assertEqual(saved.token_budgets.count(), 3)
        saved_local = profiles.get(pk=local_runner.pk)
        self.assertFalse(saved_local.budget_conflict)
        self.assertFalse(saved_local.token_budgets.exists())

    def test_project_override_holds_only_runners_with_a_matching_approved_route(self):
        default = self.subscription("Default Codex", self.budget("40% weekly"))
        alternate = self.subscription(
            "Project Claude",
            self.budget("60% weekly", weekly_remaining_percent=60),
            provider="claude",
        )
        identities = self.old.get_model("runner_control", "RunnerIdentity").objects
        unrelated = self.profile(
            "Unrelated runner", default, identity=identities.create(name="unrelated")
        )
        approved = self.profile(
            "Paused runner",
            default,
            identity=identities.create(name="approved"),
            paused=True,
        )
        legacy = self.profile(
            "Legacy approval", default, identity=identities.create(name="legacy")
        )
        explicit = self.profile(
            "Explicit review",
            default,
            identity=identities.create(name="explicit"),
            review_mode="explicit",
            review_model="gpt-6.2-sol",
            review_credential=default,
        )
        source = self.old.get_model("credentials", "Credential").objects.create(
            name="Source reader",
            provider="github",
            kind="token",
        )
        for profile in (unrelated, approved, legacy, explicit):
            profile.issue_credential = source
            profile.implementation_model = "gpt-6.2-sol"
            profile.save(update_fields=["issue_credential", "implementation_model"])
        logins = self.old.get_model("credentials", "SubscriptionLogin").objects
        for account, fingerprint in ((default, "b" * 64), (alternate, "c" * 64)):
            logins.create(
                credential_id=account.pk,
                provider=account.provider,
                account=fingerprint,
                account_owner=True,
                available=True,
            )

        def pin(profile, account, project, stage=None):
            recipient = {
                "backend": account.provider,
                "credential_id": account.pk,
                "subscription_verified": True,
                "connection_version": None,
            }
            approval = {
                **recipient,
                "identity_id": profile.identity_id,
                "repository_url": project.repository_url,
                "repository_id": project.github_repository_id,
                "repository_owner_id": project.github_owner_id,
                "source_credential_id": source.pk,
                "source_credential_version": source.secret_version,
                "publication": None,
            }
            if stage:
                approval["routes"] = {stage: recipient}
            return approval

        projects = self.old.get_model("projects", "Project").objects
        project = projects.create(
            name="Project routing",
            repository_url="https://github.com/fixture/routing",
            mode="private",
            monitored=True,
            fix_issues=True,
            review_prs=True,
            github_repository_id=71,
            github_owner_id=72,
        )
        projects.filter(pk=project.pk).update(
            runner_approvals={
                str(approved.pk): pin(approved, alternate, project, "review"),
                str(legacy.pk): pin(legacy, alternate, project),
                str(explicit.pk): pin(explicit, default, project, "review"),
            }
        )
        other = projects.create(
            name="Other project",
            repository_url="https://github.com/fixture/other",
            mode="private",
            monitored=True,
            fix_issues=True,
            github_repository_id=73,
            github_owner_id=72,
        )
        projects.filter(pk=other.pk).update(
            runner_approvals={
                str(unrelated.pk): pin(unrelated, default, other, "implementation")
            }
        )
        self.old.get_model("runner_control", "ProjectRunnerSettings").objects.create(
            project_id=project.pk,
            overrides={
                "implementation_credential_id": {
                    "mode": "replace",
                    "value": alternate.pk,
                },
                "implementation_backend": {"mode": "replace", "value": "claude"},
                "implementation_model": {
                    "mode": "replace",
                    "value": "claude-sonnet-4-6",
                },
            },
        )

        migrated = self.upgrade()
        profiles = migrated.get_model("runner_control", "RunnerSettings").objects
        for runner in (approved, legacy):
            with self.subTest(runner=runner.name):
                saved = profiles.get(pk=runner.pk)
                self.assertTrue(saved.budget_conflict)
                self.assertFalse(saved.token_budgets.exists())
                self.assertEqual(saved.paused, runner.paused)
        for runner in (unrelated, explicit):
            with self.subTest(runner=runner.name):
                saved = profiles.get(pk=runner.pk)
                self.assertFalse(saved.budget_conflict)
                self.assertIn(("weekly", "reserve", 40, 0), self.choices(saved))

    def test_credentials_with_no_legacy_policy_do_not_gain_a_reserve(self):
        subscription = self.subscription("Unbudgeted Codex")
        profile = self.profile("Unbudgeted runner", subscription)
        migrated = self.upgrade()
        saved = migrated.get_model("runner_control", "RunnerSettings").objects.get(
            pk=profile.pk
        )
        self.assertFalse(saved.budget_conflict)
        self.assertFalse(saved.token_budgets.exists())
        self.assertFalse(
            migrated.get_model("runner_control", "TokenBudgetEntry").objects.exists()
        )

    def test_empty_installation_has_no_entries_or_conflicts(self):
        migrated = self.upgrade()
        self.assertFalse(
            migrated.get_model("runner_control", "TokenBudgetEntry").objects.exists()
        )
        self.assertFalse(
            migrated.get_model("runner_control", "RunnerSettings")
            .objects.filter(budget_conflict=True)
            .exists()
        )

    def test_schema_downgrade_holds_subscriptions_that_would_lose_a_policy(self):
        budgeted = self.subscription("Budgeted Codex", self.budget("Weekly target"))
        unbudgeted = self.subscription("Unbudgeted Codex")
        self.profile("Budgeted runner", budgeted)
        self.profile("Unbudgeted runner", unbudgeted)
        self.upgrade()

        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        credentials = (
            executor.loader.project_state(self.before)
            .apps.get_model("credentials", "Credential")
            .objects
        )
        self.assertTrue(credentials.get(pk=budgeted.pk).budget_conflict)
        self.assertFalse(credentials.get(pk=unbudgeted.pk).budget_conflict)
