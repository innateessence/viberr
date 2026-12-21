import re
from collections import defaultdict
from urllib.parse import urlencode

from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from projects.models import Project
from vibearr_app.workspace_navigation import return_query

from .findings import active_findings, dismiss_finding
from .plan_presentation import present_project_names


def _project_id(values):
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,19}", values[0]):
        return None
    project_id = int(values[0])
    return project_id if 0 < project_id < 2**63 else None


@never_cache
@require_GET
def index(request):
    selection = request.GET.getlist("project")
    project_id = _project_id(selection)
    choices = present_project_names(dict(Project.objects.values_list("pk", "name")))
    invalid_project = selection not in ([], [""]) and project_id not in choices
    groups = [] if invalid_project else active_findings(project_id=project_id)
    projects = defaultdict(list)
    total = 0
    for group in groups:
        pk = group["project_id"]
        if pk not in choices:
            continue
        projects[pk].append({**group, "project_name": choices[pk]})
        total += len(group["findings"])
    return render(
        request,
        "runner_control/findings.html",
        {
            "project_choices": choices,
            "selected_project": project_id if not invalid_project else None,
            "invalid_project": invalid_project,
            "projects": list(projects.values()),
            "total": total,
            "back_query": return_query(
                "findings", urlencode({"project": project_id}) if project_id else ""
            ),
        },
    )


@never_cache
@require_POST
@csrf_protect
def dismiss(request, run_id, fingerprint):
    if dismiss_finding(run_id, fingerprint):
        messages.success(request, "Finding dismissed.")
    else:
        messages.warning(request, "That finding is no longer active.")
    project_id = _project_id(request.POST.getlist("project"))
    url = reverse("findings")
    if project_id and Project.objects.filter(pk=project_id).exists():
        url += "?" + urlencode({"project": project_id})
    return redirect(url)
