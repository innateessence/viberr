from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("credentials", "0004_subscriptionlogin")]

    operations = [
        migrations.AddField(
            model_name="credential",
            name="token_budget",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="subscriptions",
                to="runner_control.tokenbudget",
            ),
        ),
        migrations.AddField(
            model_name="credential",
            name="budget_conflict",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name="subscriptionlogin",
            name="account_owner",
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name="subscriptionlogin",
            constraint=models.UniqueConstraint(
                fields=("provider", "account"),
                condition=models.Q(account_owner=True),
                name="unique_verified_subscription_account",
            ),
        ),
    ]
