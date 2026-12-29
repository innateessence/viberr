from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0013_automatic_validation_profile")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="documentation_urls",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="project",
            name="documentation_access_version",
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
    ]
