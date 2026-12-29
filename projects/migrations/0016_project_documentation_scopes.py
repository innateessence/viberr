from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0015_project_build_outputs")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="documentation_scopes",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
