from django.db import migrations, models


def replace_profile(apps, schema_editor, old, new):
    database = schema_editor.connection.alias
    projects = apps.get_model("projects", "Project")._base_manager.using(database)
    projects.filter(validation_profile=old).update(validation_profile=new)


def forwards(apps, schema_editor):
    replace_profile(apps, schema_editor, "vibearr-python312-v1", "viberr-python312-v1")


def backwards(apps, schema_editor):
    replace_profile(apps, schema_editor, "viberr-python312-v1", "vibearr-python312-v1")


class Migration(migrations.Migration):
    dependencies = [
        ("projects", "0011_project_require_independent_review"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
        migrations.AlterField(
            model_name="project",
            name="validation_profile",
            field=models.CharField(
                blank=True,
                choices=[
                    ("viberr-python312-v1", "Viberr"),
                    ("python312-unittest-v1", "Python 3.12 unittest"),
                    ("unsupported", "No supported checks"),
                ],
                default="",
                max_length=100,
            ),
        ),
    ]
