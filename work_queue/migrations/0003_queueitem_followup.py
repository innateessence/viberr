from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("work_queue", "0002_issue_selection")]

    operations = [
        migrations.AddField(
            model_name="queueitem",
            name="followup",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
