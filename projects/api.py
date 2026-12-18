from django.http import JsonResponse

from vibearr_app.api import api_view

from .models import Project


def project_data(project):
    return {
        "id": project.pk,
        "name": project.name,
        "repository_url": project.repository_url,
        "base_branch": project.base_branch,
        "autonomous": project.issue_monitoring_enabled,
        "monitored": project.monitored,
        "fix_issues": project.fix_issues,
        "max_open_prs": project.max_open_prs,
        "github_repository_id": project.github_repository_id,
        "github_owner_id": project.github_owner_id,
        "permitted_author_ids": project.permitted_author_ids,
        "enabled_at": project.enabled_at.isoformat() if project.enabled_at else None,
        "backfill_issues": project.backfill_issues,
    }


@api_view("GET")
def projects(request):
    data = [
        {
            **project_data(project),
            "validation_profile": project.validation_profile or None,
        }
        for project in Project.objects.all()
    ]
    return JsonResponse({"projects": data})
