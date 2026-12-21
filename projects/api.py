from django.http import JsonResponse

from runner_control.configuration import configuration_document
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
        "mode": project.mode,
        "fix_issues": project.fix_issues,
        "require_independent_review": project.require_independent_review,
        "publish_prs": project.publish_prs,
        "review_prs": project.review_prs,
        "publish_reviews": project.publish_reviews,
        "analyze_project": project.analyze_project,
        "file_issues": project.file_issues,
        "max_open_prs": project.max_open_prs,
        "github_repository_id": project.github_repository_id,
        "github_owner_id": project.github_owner_id,
        "permitted_author_ids": project.permitted_author_ids,
        "enabled_at": project.enabled_at.isoformat() if project.enabled_at else None,
        "backfill_issues": project.backfill_issues,
    }


def project_fork_url(project, configured):
    fork = configured.get("fork")
    if fork is None:
        return ""
    url = f"https://github.com/{fork['repository']}.git"
    return url if project.fork_url == url else ""


@api_view("GET")
def projects(request):
    saved_projects = list(Project.objects.all())
    configured = {}
    if any(project.fork_url for project in saved_projects):
        configured = {
            row["project_id"]: row for row in configuration_document()["projects"]
        }
    data = [
        {
            **project_data(project),
            "validation_profile": project.validation_profile or None,
            "fork_url": project_fork_url(project, configured.get(project.pk, {}))
            or None,
        }
        for project in saved_projects
    ]
    return JsonResponse({"projects": data})
