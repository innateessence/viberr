import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("runner_control", "0009_rename_validation_policy_profile")]

    operations = [
        migrations.CreateModel(
            name="RetainedFix",
            fields=[
                (
                    "original",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        related_name="retained_fix",
                        serialize=False,
                        to="runner_control.run",
                    ),
                ),
                ("bundle", models.BinaryField(max_length=716800, null=True)),
                ("bundle_digest", models.CharField(max_length=64)),
                ("binding", models.JSONField()),
                (
                    "request_id",
                    models.UUIDField(editable=False, null=True, unique=True),
                ),
                ("request_authority", models.JSONField(blank=True, default=dict)),
                (
                    "request_closed_reason",
                    models.CharField(blank=True, default="", max_length=200),
                ),
                (
                    "replay",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="retained_fix_request",
                        to="runner_control.run",
                    ),
                ),
            ],
        )
    ]
