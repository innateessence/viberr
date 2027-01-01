from django import forms

from viberr_executor.build_outputs import BuildOutputError, parse_build_outputs
from viberr_runner.reference_docs import (
    MAX_CATALOG_URLS,
    MAX_DOCUMENTATION_SCOPES,
    MAX_URL_LENGTH,
    ReferenceError,
    validate_catalog,
    validate_documentation_scopes,
)

from .models import MAX_OPEN_PRS, Project, ProjectMode, ValidationChecks
from .validators import display_fork_url

KEEP_SAVED_CHECKS = "__keep_saved_checks__"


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


class DocumentationURLsField(forms.CharField):
    withheld = False
    withheld_value = "Invalid documentation URLs"

    def validate_entries(self, entries: list[str]) -> list[str]:
        return validate_catalog(entries)

    def bound_data(self, data, initial):
        return initial if data is None else super().bound_data(data, initial)

    def prepare_value(self, value):
        if not self.withheld:
            try:
                return "\n".join(
                    self.validate_entries(value)
                    if isinstance(value, list)
                    else self.clean(value)
                )
            except (forms.ValidationError, ReferenceError):
                pass
        # Keep a rejected value from being echoed or accidentally submitted as a removal.
        return self.withheld_value

    def clean(self, value):
        value = super().clean(value)
        try:
            return self.validate_entries(
                [line.strip() for line in value.splitlines() if line.strip()]
            )
        except ReferenceError as exc:
            raise forms.ValidationError(str(exc)) from None


class DocumentationScopesField(DocumentationURLsField):
    withheld_value = "Invalid documentation scopes"

    def validate_entries(self, entries: list[str]) -> list[str]:
        return validate_documentation_scopes(entries)


class BuildOutputsField(forms.CharField):
    withheld = False

    def bound_data(self, data, initial):
        return initial if data is None else super().bound_data(data, initial)

    def prepare_value(self, value):
        if not self.withheld:
            try:
                paths = (
                    parse_build_outputs(value)
                    if isinstance(value, list)
                    else self.clean(value)
                )
                return "\n".join(paths)
            except (forms.ValidationError, BuildOutputError):
                pass
        return "Invalid build output paths"

    def clean(self, value):
        value = super().clean(value)
        paths = [line for line in value.replace("\r\n", "\n").split("\n") if line]
        try:
            return list(parse_build_outputs(paths))
        except BuildOutputError:
            raise forms.ValidationError(
                "Enter up to three distinct package paths, one per line, starting with scratch/ or source/."
            ) from None


class ProjectForm(forms.ModelForm):
    publication_workflows = {
        "publish_prs": "fix_issues",
        "publish_reviews": "review_prs",
        "file_issues": "analyze_project",
    }
    _workflow_switches = (
        "monitored",
        "fix_issues",
        "require_independent_review",
        "review_prs",
        "analyze_project",
        *publication_workflows,
    )
    allowed_runners = forms.MultipleChoiceField(
        label="Allowed Code Runners",
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    mode = forms.ChoiceField(
        label="Project mode",
        choices=ProjectMode.choices,
        required=False,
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
    documentation_urls = DocumentationURLsField(
        label="Approved documentation URLs",
        required=False,
        max_length=MAX_CATALOG_URLS * (MAX_URL_LENGTH + 2),
        widget=forms.Textarea(
            attrs={"rows": 4, "spellcheck": "false", "autocomplete": "off"}
        ),
        help_text=(
            "Enter up to six exact public HTTPS pages, one per line, for initial GitHub issue fixes. "
            "Use full paths without query strings or fragments. Clear the list to revoke approval."
        ),
    )
    documentation_scopes = DocumentationScopesField(
        label="Approved documentation origins and paths",
        required=False,
        max_length=MAX_DOCUMENTATION_SCOPES * (MAX_URL_LENGTH + 2),
        widget=forms.Textarea(
            attrs={"rows": 2, "spellcheck": "false", "autocomplete": "off"}
        ),
        help_text=(
            "Allow intake to select matching links from public GitHub issue descriptions. "
            "Enter up to six HTTPS origins or path prefixes ending in a slash, one per line. "
            "For example, https://docs.zepp.com/docs/reference/. Clear the list to revoke approval."
        ),
    )
    validation_profile = forms.ChoiceField(
        label="Checks",
        choices=ValidationChecks.choices,
        required=False,
        help_text=(
            "Choose Automatic to discover build and test requirements from the repository and task. "
            "Python 3.12 unittest runs tests in tests/ without third-party packages. "
            "Reviews work with any checks selection."
        ),
    )
    build_outputs = BuildOutputsField(
        label="Build outputs",
        required=False,
        strip=False,
        widget=forms.Textarea(
            attrs={"rows": 3, "spellcheck": "false", "autocomplete": "off"}
        ),
        help_text=(
            "Leave blank to keep downloads off. With Automatic selected for Checks, enter up to three exact "
            "scratch/ or source/ package paths, one per line. Only matching ZIP evidence or file evidence with "
            "a ZIP prefix already declared in the accepted checks can be retained. The accepted checks determine "
            "what is built. Use unsigned APK, AAB and JAR packages. Signed debug APKs are withheld."
        ),
    )
    max_open_prs = forms.IntegerField(
        label="Maximum open pull requests",
        min_value=1,
        max_value=MAX_OPEN_PRS,
        initial=1,
        required=False,
        help_text=(
            "Applies to pull requests opened by Viberr, including manual tasks. "
            "Leave blank to keep the saved limit or use 1 for a new project."
        ),
    )

    def __init__(self, *args, current_checks=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["mode"] = self.instance.mode
        self._invalid_workflow_switches = []
        if self.is_bound:
            self._normalize_workflow_switches()
        field = self.fields["validation_profile"]
        saved_checks = self.instance.validation_profile
        self._unavailable_checks = (
            saved_checks
            if self.instance.pk
            and saved_checks
            and saved_checks not in ValidationChecks.values
            else ""
        )
        if self._unavailable_checks:
            field.choices = [
                (KEEP_SAVED_CHECKS, "Keep saved checks (unavailable)"),
                *ValidationChecks.choices,
            ]
            self.initial["validation_profile"] = KEEP_SAVED_CHECKS
        elif self.instance.pk and not saved_checks:
            field.choices = [("", "Use runner settings"), *ValidationChecks.choices]
            if current_checks is not None:
                label = ValidationChecks.from_policy(current_checks).label
                field.help_text += f" The default runner selection is {label}."
            self.initial["validation_profile"] = ""
        else:
            self.initial["validation_profile"] = (
                saved_checks or ValidationChecks.UNSUPPORTED
            )

    def _normalize_workflow_switches(self):
        # CheckboxInput treats most non-empty submitted strings as checked.
        data = self.data.copy()
        review = self.add_prefix("require_independent_review")
        if review not in data and self.instance.require_independent_review:
            data[review] = "on"
        for field in self._workflow_switches:
            name = self.add_prefix(field)
            if name not in data:
                continue
            values = data.getlist(name) if hasattr(data, "getlist") else [data[name]]
            if name == review and values == ["off", "on"]:
                # The project editor submits a hidden off value before the checkbox.
                data[name] = "on"
                continue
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
        for publication, workflow in self.publication_workflows.items():
            if self.add_prefix(workflow) not in data:
                data.pop(self.add_prefix(publication), None)
        self.data = data

    def set_runner_choices(self, choices, approved):
        self.fields["allowed_runners"].choices = [
            (str(choice["id"]), choice["name"]) for choice in choices
        ]
        self.initial["allowed_runners"] = sorted(approved)

    def clean(self):
        cleaned = super().clean()
        for field in self._invalid_workflow_switches:
            self.add_error(field, "Submit a single on or off value.")
        mode = self.add_prefix("mode")
        if hasattr(self.data, "getlist") and len(self.data.getlist(mode)) > 1:
            self.add_error("mode", "Submit a single project mode.")
        selected = cleaned.get("allowed_runners", [])
        if len(selected) != len(set(selected)):
            self.add_error("allowed_runners", "Select each Code Runner once.")
        for publication, workflow in self.publication_workflows.items():
            if publication in cleaned:
                cleaned[publication] = bool(
                    cleaned.get("mode") == ProjectMode.CONTRIBUTE
                    and cleaned.get(workflow)
                    and cleaned[publication]
                )
        return cleaned

    def clean_mode(self):
        return self.cleaned_data["mode"] or self.instance.mode

    def clean_validation_profile(self):
        selected = self.cleaned_data["validation_profile"]
        if not self.instance.pk:
            return selected or ValidationChecks.UNSUPPORTED
        if selected == KEEP_SAVED_CHECKS:
            return self._unavailable_checks
        return selected or self.instance.validation_profile

    def _get_validation_exclusions(self):
        exclusions = super()._get_validation_exclusions()
        if (
            self._unavailable_checks
            and self.cleaned_data.get("validation_profile") == self._unavailable_checks
        ):
            exclusions.add("validation_profile")
        return exclusions

    def clean_max_open_prs(self):
        value = self.cleaned_data["max_open_prs"]
        return self.instance.max_open_prs if value is None else value

    def clean_fork_url(self):
        if self.add_prefix("fork_url") not in self.data:
            return self.instance.fork_url
        return self.cleaned_data["fork_url"]

    def clean_documentation_urls(self):
        return self._clean_documentation_list("documentation_urls")

    def clean_documentation_scopes(self):
        return self._clean_documentation_list("documentation_scopes")

    def _clean_documentation_list(self, field):
        name = self.add_prefix(field)
        if name not in self.data:
            return getattr(self.instance, field)
        if hasattr(self.data, "getlist") and len(self.data.getlist(name)) != 1:
            self.fields[field].withheld = True
            raise forms.ValidationError("Submit a single documentation list.")
        return self.cleaned_data[field]

    def clean_build_outputs(self):
        name = self.add_prefix("build_outputs")
        if name not in self.data:
            return self.instance.build_outputs
        if hasattr(self.data, "getlist") and len(self.data.getlist(name)) != 1:
            self.fields["build_outputs"].withheld = True
            raise forms.ValidationError("Submit a single build output list.")
        return self.cleaned_data["build_outputs"]

    def withhold_build_outputs(self, error=None):
        field = self.fields["build_outputs"]
        field.withheld = True
        if error:
            self.add_error("build_outputs", error)
        else:
            field.help_text = "The saved paths are unavailable. Enter approved package paths or clear the field."

    def withhold_documentation_urls(self, error=None):
        field = self.fields["documentation_urls"]
        field.withheld = True
        if error:
            self.add_error("documentation_urls", error)
        else:
            field.help_text = "The saved URLs are unavailable. Enter approved public URLs or clear the field."

    def withhold_documentation_scopes(self, error=None):
        field = self.fields["documentation_scopes"]
        field.withheld = True
        if error:
            self.add_error("documentation_scopes", error)
        else:
            field.help_text = "The saved scopes are unavailable. Enter approved origins or paths or clear the field."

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

    class Meta:
        model = Project
        fields = [
            "name",
            "repository_url",
            "fork_url",
            "base_branch",
            "mode",
            "monitored",
            "fix_issues",
            "require_independent_review",
            "review_prs",
            "analyze_project",
            "allowed_runners",
            "publish_prs",
            "publish_reviews",
            "file_issues",
            "credential",
            "validation_profile",
            "build_outputs",
            "max_open_prs",
            "documentation_urls",
            "documentation_scopes",
            "permitted_author_ids",
            "backfill_issues",
        ]
        labels = {
            "repository_url": "Upstream GitHub repository URL",
            "credential": "Reserved GitHub credential",
            "monitored": "Monitored",
            "fix_issues": "Fix issues",
            "require_independent_review": "Require independent review",
            "review_prs": "Review PRs",
            "publish_prs": "Open and maintain Viberr pull requests",
            "publish_reviews": "Post reviews on GitHub",
            "analyze_project": "Analyze project",
            "file_issues": "File verified issues on GitHub",
            "permitted_author_ids": "Permitted GitHub author IDs",
        }
        help_texts = {
            "repository_url": "Use the HTTPS URL of the repository you want pull requests to target.",
            "base_branch": "Leave blank to use the repository's default branch.",
            "credential": (
                "Optional. Reserve this connection from GitHub publication across projects. Access for discovery "
                "and source reads is configured in Settings and Code Runners."
            ),
            "monitored": (
                "Turn off to pause discovery and new automatic work. "
                "The runner stops active automatic work at its next source check. You can still submit manual tasks."
            ),
            "fix_issues": (
                "With Monitored on, Viberr imports GitHub issues. Private fixes and their checks appear in History. "
                "Opening a pull request requires passing checks and required reviews, approved publication access "
                "and room under the open PR limit."
            ),
            "require_independent_review": (
                "With Fix issues on, require a separate review before each fix can finish or open a pull request. "
                "Uses the Code Runner’s Review PRs connection even when incoming PR monitoring is off. "
                "Any other required checks and reviews still apply."
            ),
            "review_prs": (
                "With Monitored on, review incoming pull requests, including forks. Viberr saves a private report "
                "in History. Reviews use the code runner's review model and the GitHub read credential."
            ),
            "publish_reviews": (
                "With monitoring on, future reviews can share fixed suggestions on the upstream GitHub pull request. "
                "The full report stays private. Up to 3 suggestions per review and 3 reviews per repository "
                "in any 24 hours."
            ),
            "publish_prs": (
                "Push branches to the configured fork or upstream and open or update Viberr pull requests. "
                "A human decides when to merge."
            ),
            "analyze_project": (
                "With Monitored on, scan the base branch on a schedule and save reports privately in History. "
                "Scans use the code runner's analysis model. Select Python 3.12 unittest under Checks."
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
            "name": forms.TextInput(attrs={"placeholder": "e.g. viberr"}),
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
            "require_independent_review": forms.CheckboxInput(
                attrs={
                    "aria-labelledby": "id_require_independent_review_label",
                    "aria-describedby": "id_require_independent_review_helptext",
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
            "publish_prs": forms.CheckboxInput(
                attrs={
                    "aria-labelledby": "id_publish_prs_label",
                    "aria-describedby": "id_publish_prs_helptext",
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
