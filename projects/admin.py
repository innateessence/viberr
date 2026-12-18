from django.contrib import admin

from .models import Project, ValidationChecks


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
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
        "fix_issues",
        "validation_profile",
        "max_open_prs",
    )

    def save_model(self, request, obj, form, change):
        if not change:
            obj.validation_profile = ValidationChecks.UNSUPPORTED
        super().save_model(request, obj, form, change)
