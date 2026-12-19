from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("runner_control", "0002_tokenbudget_runnersettings_token_budget"),
        ("work_queue", "0004_queueitem_pull_number"),
    ]

    operations = [
        migrations.CreateModel(
            name="FindingDismissal",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "item",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="work_queue.queueitem",
                    ),
                ),
                ("fingerprint", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("item", "fingerprint"),
                        name="unique_review_finding_dismissal",
                    ),
                ],
            },
        )
    ]
