from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("runner_control", "0007_shared_runner_turns")]

    operations = [
        migrations.AddField(
            model_name="runnersettings",
            name="implementation_enabled",
            field=models.BooleanField(default=True),
        ),
        *[
            migrations.AddField(
                model_name="runnersettings",
                name=f"{stage}_mode",
                field=models.CharField(
                    choices=[
                        ("disabled", "Disabled"),
                        ("inherit", "Use fixes connection"),
                        ("explicit", "Choose a connection"),
                    ],
                    default="inherit",
                    max_length=8,
                ),
            )
            for stage in ("review", "analysis")
        ],
        *[
            migrations.AddField(
                model_name="runnersettings",
                name=f"{stage}_credential",
                field=models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name=f"{stage}_runner_settings",
                    to="credentials.credential",
                ),
            )
            for stage in ("review", "analysis")
        ],
    ]
