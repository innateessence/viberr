import json
from base64 import b64encode

from django.http import HttpResponse, JsonResponse

from .auth import runner_api_view
from .configuration import shared_configuration


@runner_api_view("GET")
def configuration(request):
    limit_text = request.GET.get("limit", "1048576")
    offset_text = request.GET.get("offset")
    requested_revision = request.GET.get("revision")
    if (
        not limit_text.isascii()
        or not limit_text.isdecimal()
        or len(limit_text) > 7
        or not 256 <= int(limit_text) <= 1048576
        or (offset_text is None) != (requested_revision is None)
        or (
            offset_text is not None
            and (
                not offset_text.isascii()
                or not offset_text.isdecimal()
                or len(offset_text) > 10
            )
        )
    ):
        return JsonResponse(
            {"error": "Invalid configuration page request."}, status=400
        )
    limit = int(limit_text)
    offset = 0 if offset_text is None else int(offset_text)
    document = shared_configuration(request.runner_identity)
    revision = document.pop("revision")
    if requested_revision is not None and requested_revision != revision:
        return JsonResponse({"error": "Configuration changed."}, status=409)

    # Match configuration_revision() so assembled pages can be verified.
    content = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    if offset_text is None:
        prefix = f'{{"revision":"{revision}",'.encode()
        if len(prefix) + len(content) - 1 <= limit:
            return HttpResponse(prefix + content[1:], content_type="application/json")
    elif not 0 < offset < len(content):
        return JsonResponse({"error": "Invalid configuration offset."}, status=400)

    page = {"revision": revision, "offset": offset, "size": len(content), "chunk": ""}
    chunk_size = 3 * ((limit - len(JsonResponse(page).content)) // 4)
    page["chunk"] = b64encode(content[offset : offset + chunk_size]).decode("ascii")
    return JsonResponse(page)
