from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("credentials", "0006_remove_subscription_budgets"),
        ("runner_control", "0012_runner_token_budgets"),
    ]

    operations = [migrations.DeleteModel(name="TokenBudget")]
