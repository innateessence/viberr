from django import forms

from .models import Project


class ProjectForm(forms.ModelForm):
    def clean_permitted_author_ids(self):
        value = self.cleaned_data["permitted_author_ids"]
        return [] if value is None else value

    class Meta:
        model = Project
        fields = [
            "name",
            "repository_url",
            "base_branch",
            "credential",
            "monitored",
            "fix_issues",
            "permitted_author_ids",
            "backfill_issues",
        ]
        labels = {
            "repository_url": "GitHub repository URL",
            "monitored": "Monitored",
            "fix_issues": "Fix issues",
            "permitted_author_ids": "Permitted GitHub author IDs",
        }
        help_texts = {
            "repository_url": "Use an HTTPS URL, such as https://github.com/owner/repo.",
            "base_branch": "Leave blank to use the repository's default branch.",
            "credential": "Choose a saved credential. Manage credentials on the Credentials page.",
            "monitored": (
                "Turn off to pause issue discovery and prevent new claims and launches for imported issues. "
                "The runner stops active issue work at its next source check. You can still submit manual tasks."
            ),
            "fix_issues": (
                "With Monitored on, Vibearr imports GitHub issues and can work on eligible ones. "
                "Vibearr can open a pull request if the fix passes checks and the runner has publication access."
            ),
            "permitted_author_ids": "GitHub user IDs as JSON, for example [123]. Empty uses the repository owner ID.",
            "backfill_issues": "Allow open issues created before Monitored and Fix issues were first enabled together.",
        }
        widgets = {
            "permitted_author_ids": forms.TextInput(),
            "name": forms.TextInput(attrs={"placeholder": "e.g. vibearr"}),
            "repository_url": forms.URLInput(
                attrs={"placeholder": "https://github.com/owner/repo"}
            ),
            "base_branch": forms.TextInput(attrs={"placeholder": "Repository default"}),
            "monitored": forms.CheckboxInput(
                attrs={
                    "aria-labelledby": "id_monitored_label",
                    "aria-describedby": "id_monitored_helptext",
                }
            ),
            "fix_issues": forms.CheckboxInput(
                attrs={
                    "aria-labelledby": "id_fix_issues_label",
                    "aria-describedby": "id_fix_issues_helptext",
                }
            ),
        }
