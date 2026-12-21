from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("projects", "0010_project_access"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="require_independent_review",
            field=models.BooleanField(default=False),
            preserve_default=False,
        ),
        migrations.AlterField(
            model_name="project",
            name="require_independent_review",
            field=models.BooleanField(default=True),
        ),
    ]
