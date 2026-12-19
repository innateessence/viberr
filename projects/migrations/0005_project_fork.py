from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0004_project_validation_profile")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="fork_url",
            field=models.URLField(blank=True, default="", max_length=500),
        ),
        migrations.AddField(
            model_name="project",
            name="github_fork_repository_id",
            field=models.PositiveBigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="project",
            name="github_fork_owner_id",
            field=models.PositiveBigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="project",
            name="github_fork_authority_version",
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
    ]
