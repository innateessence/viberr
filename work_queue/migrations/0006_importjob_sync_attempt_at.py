from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("work_queue", "0005_queueitem_analysis")]

    operations = [
        migrations.AddField(
            model_name="importjob",
            name="sync_attempt_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
