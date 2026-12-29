from django import forms
from django.contrib import admin

from .models import Project, ValidationChecks


class ProjectAdminForm(forms.ModelForm):
    fork_url = forms.CharField(
        label="Fork URL", required=False, disabled=True, help_text="Manage in Projects."
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["fork_url"] = "Configured" if self.instance.fork_url else ""

    def clean_fork_url(self):
        return self.instance.fork_url


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    form = ProjectAdminForm
    exclude = (
        "review_prs",
        "publish_reviews",
        "analyze_project",
        "file_issues",
        "documentation_urls",
        "documentation_scopes",
    )
    list_display = (
        "id",
        "name",
        "repository_url",
        "base_branch",
        "monitored",
        "fix_issues",
        "credential",
    )
    list_select_related = ("credential",)
    list_filter = ("monitored", "fix_issues")
    search_fields = ("name", "repository_url")
    readonly_fields = (
        "id",
        "created_at",
        "updated_at",
        "monitored",
        "mode",
        "fix_issues",
        "require_independent_review",
        "publish_prs",
        "validation_profile",
        "max_open_prs",
    )

    def save_model(self, request, obj, form, change):
        if not change:
            obj.validation_profile = ValidationChecks.UNSUPPORTED
        super().save_model(request, obj, form, change)
