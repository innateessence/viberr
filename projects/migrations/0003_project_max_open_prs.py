import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0002_project_monitoring")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="max_open_prs",
            field=models.PositiveSmallIntegerField(
                default=1,
                validators=[
                    django.core.validators.MinValueValidator(1),
                    django.core.validators.MaxValueValidator(32767),
                ],
            ),
        ),
        migrations.AddConstraint(
            model_name="project",
            constraint=models.CheckConstraint(
                check=models.Q(max_open_prs__gte=1, max_open_prs__lte=32767),
                name="projects_project_max_open_prs_valid",
            ),
        ),
    ]
