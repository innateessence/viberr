import django.db.models.deletion
from django.core.validators import MinValueValidator
from django.db import migrations, models


def pause_for_upgrade(apps, schema_editor):
    profiles = apps.get_model("runner_control", "RunnerSettings").objects.using(
        schema_editor.connection.alias
    )
    profiles.filter(enabled=True).update(enabled=False)
    assigned = list(profiles.exclude(identity_id=None).values_list("pk", flat=True)[:2])
    if len(assigned) == 1:
        profiles.filter(pk=assigned[0]).update(priority=0)


class Migration(migrations.Migration):
    dependencies = [("runner_control", "0006_subscription_budgets")]

    operations = [
        migrations.AlterField(
            model_name="runnersettings",
            name="identity",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="configuration",
                to="runner_control.runneridentity",
            ),
        ),
        migrations.AddField(
            model_name="runnersettings",
            name="priority",
            field=models.PositiveIntegerField(default=2147483647, editable=False),
        ),
        migrations.AddField(
            model_name="runnersettings",
            name="tasks_per_turn",
            field=models.PositiveIntegerField(
                blank=True, null=True, validators=[MinValueValidator(1)]
            ),
        ),
        migrations.AddConstraint(
            model_name="runnersettings",
            constraint=models.CheckConstraint(
                check=models.Q(tasks_per_turn__isnull=True)
                | models.Q(tasks_per_turn__gt=0),
                name="runner_tasks_per_turn_positive",
            ),
        ),
        migrations.AddField(
            model_name="runneridentity",
            name="ordinary_turn",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="runneridentity",
            name="drain_turn",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.RemoveField(model_name="runnersettings", name="tasks_per_window"),
        migrations.RunPython(pause_for_upgrade, migrations.RunPython.noop),
    ]
