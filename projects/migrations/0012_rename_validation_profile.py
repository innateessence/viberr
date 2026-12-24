from django.db import migrations, models


def replace_profile(apps, schema_editor, old, new):
    database = schema_editor.connection.alias
    projects = apps.get_model("projects", "Project")._base_manager.using(database)
    projects.filter(validation_profile=old).update(validation_profile=new)

    settings = apps.get_model("runner_control", "RunnerSettings").objects.using(
        database
    )
    for profile in settings.filter(execution_policy__validation_profile=old).iterator():
        profile.execution_policy["validation_profile"] = new
        profile.save(using=database, update_fields=["execution_policy"])

    overrides = apps.get_model("runner_control", "ProjectRunnerSettings").objects.using(
        database
    )
    matching = overrides.filter(
        overrides__execution_policy__value__validation_profile=old
    )
    for override in matching.iterator():
        override.overrides["execution_policy"]["value"]["validation_profile"] = new
        override.save(using=database, update_fields=["overrides"])


def forwards(apps, schema_editor):
    replace_profile(apps, schema_editor, "vibearr-python312-v1", "viberr-python312-v1")


def backwards(apps, schema_editor):
    replace_profile(apps, schema_editor, "viberr-python312-v1", "vibearr-python312-v1")


class Migration(migrations.Migration):
    dependencies = [
        ("projects", "0011_project_require_independent_review"),
        ("runner_control", "0008_task_routes"),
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
