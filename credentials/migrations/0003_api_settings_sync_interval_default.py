import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("credentials", "0002_initial")]

    operations = [
        migrations.AlterField(
            model_name="apisettings",
            name="auto_sync_interval_seconds",
            field=models.PositiveIntegerField(
                default=900,
                validators=[
                    django.core.validators.MinValueValidator(60),
                    django.core.validators.MaxValueValidator(86400),
                ],
            ),
        ),
    ]
