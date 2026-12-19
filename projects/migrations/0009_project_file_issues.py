from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("projects", "0008_project_analysis")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="file_issues",
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name="project",
            constraint=models.CheckConstraint(
                check=models.Q(file_issues=False) | models.Q(analyze_project=True),
                name="projects_filing_requires_analysis",
            ),
        ),
    ]
