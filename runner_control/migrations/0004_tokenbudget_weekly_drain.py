from django.core.validators import MaxValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("runner_control", "0003_findingdismissal")]

    operations = [
        migrations.AddField(
            model_name="tokenbudget",
            name="drain_at_hours",
            field=models.PositiveSmallIntegerField(
                default=0, validators=[MaxValueValidator(167)]
            ),
        ),
        migrations.AddField(
            model_name="tokenbudget",
            name="drain_remaining_percent",
            field=models.PositiveSmallIntegerField(
                default=5, validators=[MaxValueValidator(100)]
            ),
        ),
        migrations.AlterField(
            model_name="tokenbudget",
            name="drain_at_hours",
            field=models.PositiveSmallIntegerField(
                default=24, validators=[MaxValueValidator(167)]
            ),
        ),
        migrations.AddConstraint(
            model_name="tokenbudget",
            constraint=models.CheckConstraint(
                check=models.Q(drain_at_hours=0)
                | models.Q(
                    drain_remaining_percent__lte=models.F("weekly_remaining_percent")
                ),
                name="token_budget_drain_target_within_weekly_reserve",
            ),
        ),
    ]
