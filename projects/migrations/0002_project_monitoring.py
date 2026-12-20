from django.db import migrations, models


def migrate_monitoring(apps, schema_editor):
    projects = apps.get_model("projects", "Project").all_objects.using(
        schema_editor.connection.alias
    )
    projects.filter(autonomous=True).update(monitored=True, fix_issues=True)


def restore_autonomous(apps, schema_editor):
    projects = apps.get_model("projects", "Project").all_objects.using(
        schema_editor.connection.alias
    )
    projects.filter(monitored=True, fix_issues=True).update(autonomous=True)


class Migration(migrations.Migration):
    dependencies = [("projects", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="monitored",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="project",
            name="fix_issues",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(migrate_monitoring, restore_autonomous),
        migrations.RemoveField(model_name="project", name="autonomous"),
    ]
