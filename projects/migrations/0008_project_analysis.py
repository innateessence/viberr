from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0007_project_publish_reviews")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="analyze_project",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="project",
            name="sync_analysis_failed",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name="project",
            name="sync_analysis_not_before",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
    ]
