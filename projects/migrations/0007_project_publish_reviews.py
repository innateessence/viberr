from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0006_project_review_prs")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="publish_reviews",
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name="project",
            constraint=models.CheckConstraint(
                check=models.Q(publish_reviews=False) | models.Q(review_prs=True),
                name="projects_publication_requires_reviews",
            ),
        ),
    ]
