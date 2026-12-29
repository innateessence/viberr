from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("credentials", "0005_subscription_budgets"),
        ("runner_control", "0012_runner_token_budgets"),
    ]

    operations = [
        migrations.RemoveField(model_name="credential", name="token_budget"),
        migrations.RemoveField(model_name="credential", name="budget_conflict"),
    ]
