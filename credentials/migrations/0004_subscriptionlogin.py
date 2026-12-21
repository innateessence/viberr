import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("credentials", "0003_api_settings_sync_interval_default"),
        ("runner_control", "0005_runnersettings_task_models"),
    ]

    operations = [
        migrations.CreateModel(
            name="SubscriptionLogin",
            fields=[
                (
                    "credential_id",
                    models.PositiveBigIntegerField(primary_key=True, serialize=False),
                ),
                ("provider", models.CharField(max_length=20)),
                ("attempt", models.UUIDField(null=True)),
                ("cancel_requested", models.BooleanField(default=False)),
                ("expires_at", models.DateTimeField(db_index=True, null=True)),
                ("session", models.CharField(blank=True, max_length=64)),
                ("runner_proof", models.CharField(blank=True, max_length=64)),
                ("version", models.PositiveIntegerField(default=0)),
                ("account", models.CharField(blank=True, max_length=64)),
                ("available", models.BooleanField(default=False)),
                ("disconnected_at", models.DateTimeField(null=True)),
                ("cleanup_pending", models.BooleanField(default=False)),
                ("cleanup_checked_at", models.DateTimeField(null=True)),
                (
                    "runner",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to="runner_control.runneridentity",
                    ),
                ),
            ],
        )
    ]
