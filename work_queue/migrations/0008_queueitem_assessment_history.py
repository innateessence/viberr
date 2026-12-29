from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("work_queue", "0007_queueitem_assessment")]

    operations = [
        migrations.AddField(
            model_name="queueitem",
            name="assessment_history",
            field=models.JSONField(blank=True, default=list, editable=False),
        ),
    ]
