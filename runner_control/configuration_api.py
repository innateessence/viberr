from django.http import JsonResponse

from .auth import runner_api_view
from .configuration import configuration_document


@runner_api_view("GET")
def configuration(request):
    document = configuration_document(request.runner_identity)
    document["projects"] = [
        entry for entry in document["projects"] if entry["access_approved"]
    ]
    references = {
        value
        for project in document["projects"]
        for field, value in project["effective"].items()
        if field.endswith("credential_id")
    }
    document["credentials"] = [
        entry for entry in document["credentials"] if entry["id"] in references
    ]
    return JsonResponse(document)
