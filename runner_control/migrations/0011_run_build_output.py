import uuid

import django.db.models.deletion
import django.db.models.functions.text
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("runner_control", "0010_retainedfix")]

    operations = [
        migrations.CreateModel(
            name="RunBuildOutput",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("operation_id", models.UUIDField()),
                ("path", models.CharField(max_length=512)),
                ("tested_commit", models.CharField(max_length=64)),
                ("size", models.PositiveIntegerField()),
                ("sha256", models.CharField(max_length=64)),
                ("expires_at", models.DateTimeField(db_index=True)),
                ("content", models.BinaryField(max_length=67108864)),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="build_outputs",
                        to="runner_control.run",
                    ),
                ),
                (
                    "validation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="runner_control.runevidence",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("run", "path"), name="runner_build_output_path"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("size", django.db.models.functions.text.Length("content")),
                            ("size__gt", 0),
                            ("size__lte", 67108864),
                        ),
                        name="runner_build_output_size",
                    ),
                ],
            },
        ),
    ]
