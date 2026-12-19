from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0005_project_fork")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="review_prs",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="project",
            name="sync_review_failed",
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
