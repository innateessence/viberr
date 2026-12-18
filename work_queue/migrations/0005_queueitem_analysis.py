from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("work_queue", "0004_queueitem_pull_number")]

    operations = [
        migrations.AlterField(
            model_name="queueitem",
            name="source",
            field=models.CharField(
                choices=[
                    ("manual", "Manual"),
                    ("github", "GitHub issue"),
                    ("pr", "GitHub pull request"),
                    ("scan", "Project analysis"),
                ],
                default="manual",
                max_length=6,
            ),
        ),
        migrations.AddField(
            model_name="queueitem",
            name="analysis_last_claim_day",
            field=models.DateField(blank=True, editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name="queueitem",
            constraint=models.UniqueConstraint(
                fields=("project",),
                condition=models.Q(source="scan"),
                name="unique_project_analysis",
            ),
        ),
    ]
