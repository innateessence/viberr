from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.debug import sensitive_variables

from viberr_app.api import read_body
from work_queue.github import GitHubAPIError
from work_queue.models import QueueItem
from work_queue.services import (
    ISSUE_MONITORING_DISABLED,
    RepositoryObservationSuperseded,
    refresh_issue_for_launch,
)

from .api import run_response
from .auth import runner_api_view
from .configuration import authorize_project_access, configuration_for_run
from .native_services import authorize, authorize_fork, lock_scope, pending_publication
from .retained_selection import is_replay, replay_fix, retained_requirements
from .secrets import issue_source_credential
from .services import (
    RunConflict,
    is_analysis_run,
    is_review_run,
    lock_controller,
    owned_run,
    uuid_field,
    verify_active,
)


@runner_api_view("POST")
@sensitive_variables()
def refresh_source(request, run_id):
    data = read_body(request, ["claim_token", "mode", "operation_id"])
    claim_token = uuid_field(data, "claim_token")
    mode = data.get("mode")
    if mode is not None and (
        not isinstance(mode, str)
        or mode not in {"initial", "continuation", "publication"}
    ):
        return JsonResponse(
            {"error": "Choose initial, continuation or publication source mode."},
            status=400,
        )
    operation_id = uuid_field(data, "operation_id") if mode == "publication" else None
    if operation_id is None and "operation_id" in data:
        raise ValidationError(
            {"operation_id": "Use an operation ID with publication mode."}
        )

    def operation():
        with transaction.atomic():
            lock_controller(request.runner_identity)
            run = owned_run(request.runner_identity, run_id)
            verify_active(run, claim_token)
            if is_review_run(run):
                raise RunConflict("Use the private review source endpoint.")
            if is_analysis_run(run):
                raise RunConflict("Use the private analysis source endpoint.")
            authorize_project_access(run, configuration_for_run(run), "native")
            previous_repository = run.item.project
            if (
                mode is None
                and run.configuration_snapshot.get("issue_intake_required") is True
            ):
                raise ValidationError(
                    {"mode": "Choose initial or continuation source mode."}
                )
        token, credential = "", None
        if run.item.source == "github" or mode is not None:
            selected = issue_source_credential(
                request.runner_identity, run_id, claim_token
            )
            token = selected["material"]["secret"]
            credential = selected["credential"]
        try:
            snapshot = refresh_issue_for_launch(
                item_id=run.item_id,
                claim_token=claim_token,
                token=token,
                runner=request.runner_identity,
                run_id=run_id,
                mode=mode,
                operation_id=operation_id,
                credential=credential,
            )
        except RepositoryObservationSuperseded:
            return JsonResponse(
                {
                    "code": "source_observation_superseded",
                    "error": "A newer repository observation superseded this read; collect fresh source context.",
                },
                status=409,
            )
        except GitHubAPIError:
            action = "publication" if mode == "publication" else "launch"
            return JsonResponse(
                {
                    "error": f"Fresh GitHub context is unavailable; wait before {action}."
                },
                status=503,
            )
        with transaction.atomic():
            lock_controller(request.runner_identity)
            run, document = lock_scope(
                owned_run(request.runner_identity, run_id), claim_token
            )
            project = run.item.project
            repository_id = snapshot.get("repository_id")
            source_policy = run.configuration_snapshot.get("source_policy", {})
            owner_id = (
                snapshot.get("repository_owner_id")
                or source_policy.get("owner_id")
                or previous_repository.github_owner_id
            )
            if (
                (mode is not None or repository_id is not None)
                and repository_id != project.github_repository_id
                or owner_id is not None
                and owner_id != project.github_owner_id
            ):
                raise RunConflict("Repository authority changed after source refresh.")
            if mode is None:
                authorize_project_access(run, document, "native")
                authorize_fork(run, document)
                if (
                    run.item.source == QueueItem.Source.GITHUB
                    and not project.issue_monitoring_enabled
                ):
                    raise RunConflict(ISSUE_MONITORING_DISABLED)
                return JsonResponse({"source_snapshot": snapshot})
            authorize(run, document)
            if mode == "publication":
                pending_publication(run, operation_id)
            requirements = {}
            if is_replay(run) and mode == "initial":
                requirements["retained_requirements"] = retained_requirements(
                    replay_fix(run).original
                )
            return JsonResponse(
                {
                    "source_snapshot": snapshot,
                    "repository": {
                        "repository_id": project.github_repository_id,
                        "owner_id": project.github_owner_id,
                        "repository_url": project.repository_url,
                        "default_branch": project.github_default_branch,
                        "authority_version": project.github_authority_version,
                    },
                    "eligible": True,
                    "reason": "",
                    **requirements,
                }
            )

    return run_response(operation)
