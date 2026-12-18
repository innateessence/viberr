from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0003_project_max_open_prs")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="validation_profile",
            field=models.CharField(
                blank=True,
                choices=[
                    ("vibearr-python312-v1", "Vibearr"),
                    ("python312-unittest-v1", "Python 3.12 unittest"),
                    ("unsupported", "No supported checks"),
                ],
                default="",
                max_length=100,
            ),
        ),
    ]
