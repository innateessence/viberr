import re

from django.db import migrations, models


def migrate_access(apps, schema_editor):
    db = schema_editor.connection.alias
    projects = apps.get_model("projects", "Project")._base_manager.using(db)
    settings = apps.get_model("runner_control", "RunnerSettings").objects.using(db)
    project_settings = apps.get_model(
        "runner_control", "ProjectRunnerSettings"
    ).objects.using(db)
    credentials = apps.get_model("credentials", "Credential")._base_manager.using(db)
    api = apps.get_model("credentials", "APISettings").objects.using(db)
    logins = apps.get_model("credentials", "SubscriptionLogin").objects.using(db)

    profiles = list(settings.exclude(identity_id=None)[:2])
    profile = profiles[0] if len(profiles) == 1 else None
    overrides = dict(project_settings.values_list("project_id", "overrides"))
    read_references = {
        *api.values_list("github_credential_id", flat=True),
        *projects.filter(deleted_at=None).values_list("credential_id", flat=True),
        *settings.values_list("issue_credential_id", flat=True),
        *(
            entry["value"]
            for fields in overrides.values()
            if (entry := fields.get("issue_credential_id", {})).get("mode") == "replace"
        ),
    }
    active = {
        row.pk: row for row in credentials.filter(revoked_at=None, deleted_at=None)
    }
    kinds = {"codex": "login", "claude": "login", "opencode": "connection"}
    verified = {
        (reference, provider)
        for reference, provider, account in logins.filter(
            account_owner=True, disconnected_at=None
        ).values_list("credential_id", "provider", "account")
        if re.fullmatch(r"[a-f0-9]{64}", account)
    }

    def selected(project, field):
        entry = overrides.get(project.pk, {}).get(field, {})
        if entry.get("mode") == "replace":
            return entry.get("value")
        return None if entry.get("mode") == "clear" else getattr(profile, field)

    def token(project, field):
        credential = active.get(selected(project, field))
        if (
            credential
            and credential.provider == "github"
            and credential.kind == "token"
        ):
            return credential
        return None

    def recipient(project):
        if profile is None or (
            project.github_repository_id is not None and project.github_owner_id is None
        ):
            return None
        backend = selected(project, "implementation_backend")
        account = active.get(selected(project, "implementation_credential_id"))
        source = token(project, "issue_credential_id")
        if (
            not account
            or not source
            or account.provider != backend
            or account.kind != kinds.get(backend)
            or (
                backend in {"codex", "claude"} and (account.pk, backend) not in verified
            )
        ):
            return None
        writer = token(project, "repository_credential_id")
        publication = None
        if writer and writer.pk not in read_references:
            publication = {
                "credential_id": writer.pk,
                "secret_version": writer.secret_version,
                "fork_url": project.fork_url,
            }
        return {
            "identity_id": profile.identity_id,
            "backend": backend,
            "credential_id": account.pk,
            "subscription_verified": backend in {"codex", "claude"},
            "connection_version": (
                account.secret_version if backend == "opencode" else None
            ),
            "repository_url": project.repository_url,
            "repository_id": project.github_repository_id,
            "repository_owner_id": project.github_owner_id,
            "source_credential_id": source.pk,
            "source_credential_version": source.secret_version,
            "publication": publication,
        }

    for project in projects.filter(deleted_at=None).iterator():
        if not (project.fix_issues or project.review_prs or project.analyze_project):
            continue
        approval = recipient(project)
        publish_prs = bool(
            approval
            and approval["publication"]
            and project.fix_issues
            and (project.monitored or project.enabled_at)
            and (selected(project, "execution_policy") or {}).get("delivery_mode")
            == "pull_request"
        )
        mode = "observe"
        if publish_prs or project.publish_reviews or project.file_issues:
            mode = "contribute"
        elif approval:
            mode = "private"
        projects.filter(pk=project.pk).update(
            mode=mode,
            publish_prs=publish_prs,
            runner_approvals={str(profile.pk): approval} if approval else {},
        )


class Migration(migrations.Migration):
    dependencies = [
        ("projects", "0009_project_file_issues"),
        ("runner_control", "0006_subscription_budgets"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="mode",
            field=models.CharField(
                choices=[
                    ("observe", "Observe"),
                    ("private", "Private"),
                    ("contribute", "Contribute"),
                ],
                default="observe",
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="project",
            name="publish_prs",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="project",
            name="runner_approvals",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
        migrations.AddField(
            model_name="project",
            name="access_version",
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
        migrations.AddField(
            model_name="project",
            name="pr_access_version",
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
        migrations.AddConstraint(
            model_name="project",
            constraint=models.CheckConstraint(
                check=models.Q(publish_prs=False) | models.Q(fix_issues=True),
                name="projects_publication_requires_fixes",
            ),
        ),
        migrations.RunPython(migrate_access, migrations.RunPython.noop),
    ]
