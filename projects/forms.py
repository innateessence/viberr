from django import forms

from .models import MAX_OPEN_PRS, Project, ValidationChecks
from .validators import display_fork_url


class ForkURLField(forms.CharField):
    withheld = False

    def bound_data(self, data, initial):
        return initial if data is None else super().bound_data(data, initial)

    def prepare_value(self, value):
        if self.withheld:
            return "Invalid fork URL"
        if not value or (isinstance(value, str) and not value.strip()):
            return ""
        # Keep an invalid input invalid without echoing possible embedded credentials.
        return display_fork_url(value) or "Invalid fork URL"


class ProjectForm(forms.ModelForm):
    _workflow_switches = (
        "monitored",
        "fix_issues",
        "review_prs",
        "publish_reviews",
        "analyze_project",
        "file_issues",
    )
    fork_url = ForkURLField(
        label="Fork URL",
        max_length=500,
        required=False,
        widget=forms.URLInput(attrs={"placeholder": "https://github.com/owner/fork"}),
        help_text=(
            "With publication access, push branches to this existing fork and open pull requests upstream. "
            "Leave blank to use the upstream repository for branches."
        ),
    )
    validation_profile = forms.ChoiceField(
        label="Checks",
        choices=ValidationChecks.choices,
        required=False,
        help_text=(
            "Python 3.12 unittest runs tests in tests/ without third-party packages. "
            "Reviews work with any checks selection."
        ),
    )
    max_open_prs = forms.IntegerField(
        label="Maximum open pull requests",
        min_value=1,
        max_value=MAX_OPEN_PRS,
        initial=1,
        required=False,
        help_text=(
            "Applies to pull requests opened by Vibearr, including manual tasks. "
            "Leave blank to keep the saved limit or use 1 for a new project."
        ),
    )

    def __init__(self, *args, current_checks=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._invalid_workflow_switches = []
        if self.is_bound:
            self._normalize_workflow_switches()
        if self.instance.pk and not self.instance.validation_profile:
            field = self.fields["validation_profile"]
            field.choices = [("", "Use runner settings"), *ValidationChecks.choices]
            if current_checks is not None:
                label = ValidationChecks.from_policy(current_checks).label
                field.help_text += f" The default runner selection is {label}."
            self.initial["validation_profile"] = ""
        else:
            self.initial["validation_profile"] = (
                self.instance.validation_profile or ValidationChecks.UNSUPPORTED
            )

    def _normalize_workflow_switches(self):
        # CheckboxInput treats most non-empty submitted strings as checked.
        data = self.data.copy()
        for field in self._workflow_switches:
            name = self.add_prefix(field)
            if name not in data:
                continue
            values = data.getlist(name) if hasattr(data, "getlist") else [data[name]]
            if values == ["on"]:
                continue
            if len(values) != 1 or str(values[0]).casefold() not in {
                "",
                "off",
                "0",
                "false",
            }:
                self._invalid_workflow_switches.append(field)
            del data[name]
        for workflow, publication in (
            ("review_prs", "publish_reviews"),
            ("analyze_project", "file_issues"),
        ):
            if self.add_prefix(workflow) not in data:
                data.pop(self.add_prefix(publication), None)
        self.data = data

    def clean(self):
        cleaned = super().clean()
        for field in self._invalid_workflow_switches:
            self.add_error(field, "Submit a single on or off value.")
        return cleaned

    def clean_validation_profile(self):
        selected = self.cleaned_data["validation_profile"]
        if not self.instance.pk:
            return selected or ValidationChecks.UNSUPPORTED
        return selected or self.instance.validation_profile

    def clean_max_open_prs(self):
        value = self.cleaned_data["max_open_prs"]
        return self.instance.max_open_prs if value is None else value

    def clean_fork_url(self):
        if self.add_prefix("fork_url") not in self.data:
            return self.instance.fork_url
        return self.cleaned_data["fork_url"]

    def withhold_fork_url(self, error=None):
        field = self.fields["fork_url"]
        field.withheld = True
        if error:
            self.add_error("fork_url", error)
        else:
            field.help_text = "The saved fork URL is unavailable. Enter a valid fork URL or clear the field to remove it."

    def clean_permitted_author_ids(self):
        value = self.cleaned_data["permitted_author_ids"]
        return [] if value is None else value

    def clean_publish_reviews(self):
        return self.cleaned_data["review_prs"] and self.cleaned_data["publish_reviews"]

    def clean_file_issues(self):
        return self.cleaned_data["analyze_project"] and self.cleaned_data["file_issues"]

    class Meta:
        model = Project
        fields = [
            "name",
            "repository_url",
            "fork_url",
            "base_branch",
            "credential",
            "monitored",
            "fix_issues",
            "review_prs",
            "publish_reviews",
            "analyze_project",
            "file_issues",
            "validation_profile",
            "max_open_prs",
            "permitted_author_ids",
            "backfill_issues",
        ]
        labels = {
            "repository_url": "Upstream GitHub repository URL",
            "monitored": "Monitored",
            "fix_issues": "Fix issues",
            "review_prs": "Review PRs",
            "publish_reviews": "Post reviews on GitHub",
            "analyze_project": "Analyze project",
            "file_issues": "File verified issues on GitHub",
            "permitted_author_ids": "Permitted GitHub author IDs",
        }
        help_texts = {
            "repository_url": "Use the HTTPS URL of the repository you want pull requests to target.",
            "base_branch": "Leave blank to use the repository's default branch.",
            "credential": "Choose a saved credential. Manage credentials on the Credentials page.",
            "monitored": (
                "Turn off to pause discovery and new automatic work. "
                "The runner stops active automatic work at its next source check. You can still submit manual tasks."
            ),
            "fix_issues": (
                "With Monitored on, Vibearr imports GitHub issues. Supported checks enable work on eligible ones. "
                "A pull request requires passing checks, runner publication access and room under the open PR limit."
            ),
            "review_prs": (
                "With Monitored on, review open pull requests, including forks. Vibearr saves a private report "
                "in History. Reviews use the coding runner's review model and the GitHub read credential."
            ),
            "publish_reviews": (
                "With monitoring on, future reviews can share fixed suggestions on the upstream GitHub pull request. "
                "The full report stays private. Up to 3 suggestions per review and 3 reviews per repository "
                "in any 24 hours."
            ),
            "analyze_project": (
                "With Monitored on, scan the base branch on a schedule and save reports privately in History. "
                "Scans use the coding runner's analysis model. Select Python 3.12 unittest under Checks."
            ),
            "file_issues": (
                "Report eligible verified calculation failures from future scans to the upstream repository. "
                "Requires runner publication access. Up to 1 issue per repository in any 24 hours."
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
            "review_prs": forms.CheckboxInput(
                attrs={
                    "aria-labelledby": "id_review_prs_label",
                    "aria-describedby": "id_review_prs_helptext",
                }
            ),
            "publish_reviews": forms.CheckboxInput(
                attrs={
                    "aria-labelledby": "id_publish_reviews_label",
                    "aria-describedby": "id_publish_reviews_helptext",
                }
            ),
            "analyze_project": forms.CheckboxInput(
                attrs={
                    "aria-labelledby": "id_analyze_project_label",
                    "aria-describedby": "id_analyze_project_helptext",
                }
            ),
            "file_issues": forms.CheckboxInput(
                attrs={
                    "aria-labelledby": "id_file_issues_label",
                    "aria-describedby": "id_file_issues_helptext",
                }
            ),
        }
