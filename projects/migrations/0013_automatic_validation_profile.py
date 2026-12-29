from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0012_rename_validation_profile")]

    operations = [
        migrations.AlterField(
            model_name="project",
            name="validation_profile",
            field=models.CharField(
                blank=True,
                choices=[
                    ("automatic-v1", "Automatic"),
                    ("viberr-python312-v1", "Viberr"),
                    ("python312-unittest-v1", "Python 3.12 unittest"),
                    ("unsupported", "No supported checks"),
                ],
                default="",
                max_length=100,
            ),
        ),
    ]
