from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0014_project_documentation_urls")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="build_outputs",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
