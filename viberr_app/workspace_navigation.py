from urllib.parse import urlencode, urlsplit

from django.core.signing import BadSignature, Signer
from django.urls import reverse


WORKSPACE_LABELS = {
    "project_list": "Projects",
    "index": "Queue",
    "runner_activity": "Activity",
    "findings": "Findings",
    "runner_plan_history": "History",
}


def workspace_url(route, query="", fragment=""):
    path = reverse(route)
    return path + (f"?{query}" if query else "") + (f"#{fragment}" if fragment else "")


def return_query(route, query="", fragment=""):
    target = workspace_url(route, query, fragment)
    return urlencode({"back": Signer(salt="workspace-return").sign(target)})


def return_link(request, default, *origins):
    paths = {reverse(route): route for route in (default, *origins)}
    values = request.GET.getlist("back")
    if len(values) == 1 and len(values[0]) <= 4096:
        try:
            target = Signer(salt="workspace-return").unsign(values[0])
        except BadSignature:
            pass
        else:
            if route := paths.get(urlsplit(target).path):
                return target, WORKSPACE_LABELS[route], urlencode({"back": values[0]})
    return reverse(default), WORKSPACE_LABELS[default], ""
