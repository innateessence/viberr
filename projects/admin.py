from django.contrib import admin

from .models import Project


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
        "max_open_prs",
    )
