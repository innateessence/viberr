from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("work_queue", "0006_importjob_sync_attempt_at")]

    operations = [
        migrations.AddField(
            model_name="queueitem",
            name="assessment",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
        migrations.AddField(
            model_name="queueitem",
            name="assessment_version",
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
    ]
