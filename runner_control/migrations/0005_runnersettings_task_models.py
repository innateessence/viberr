from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("runner_control", "0004_tokenbudget_weekly_drain")]

    operations = [
        migrations.AddField(
            model_name="runnersettings",
            name="review_model",
            field=models.CharField(blank=True, max_length=200),
        ),
        migrations.AddField(
            model_name="runnersettings",
            name="analysis_model",
            field=models.CharField(blank=True, max_length=200),
        ),
    ]
