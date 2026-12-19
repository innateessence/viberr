from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("work_queue", "0003_queueitem_followup")]

    operations = [
        migrations.AddField(
            model_name="queueitem",
            name="pull_number",
            field=models.PositiveBigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AlterField(
            model_name="queueitem",
            name="source",
            field=models.CharField(
                choices=[
                    ("manual", "Manual"),
                    ("github", "GitHub issue"),
                    ("pr", "GitHub pull request"),
                ],
                default="manual",
                max_length=6,
            ),
        ),
        migrations.AddConstraint(
            model_name="queueitem",
            constraint=models.UniqueConstraint(
                fields=("project", "github_repository_id", "pull_number"),
                name="unique_project_github_pull",
            ),
        ),
        migrations.AddConstraint(
            model_name="queueitem",
            constraint=models.CheckConstraint(
                check=models.Q(
                    source="pr",
                    pull_number__isnull=False,
                    pull_number__gt=0,
                    github_repository_id__isnull=False,
                    github_repository_id__gt=0,
                    issue_number__isnull=True,
                )
                | (~models.Q(source="pr") & models.Q(pull_number__isnull=True)),
                name="queue_pull_identity_valid",
            ),
        ),
    ]
