from django.urls import path

from . import (
    api,
    build_output_api,
    configuration_api,
    gate_api,
    plan_api,
    secrets,
    operations_api,
    native_api,
    factory_api,
)

from . import (
    analysis_source,
    issue_filing,
    recovery_api,
    retained_fix_api,
    review_feedback,
    review_source,
    source_api,
    triage_source,
)

urlpatterns = [
    path(
        "runs/<uuid:run_id>/retained-fix/",
        retained_fix_api.upload,
        name="runner_retained_fix",
    ),
    path(
        "runs/<uuid:run_id>/retained-fix/read/",
        retained_fix_api.read,
        name="runner_retained_fix_read",
    ),
    path(
        "runs/<uuid:run_id>/build-outputs/<uuid:validation_id>/<uuid:operation_id>/",
        build_output_api.upload,
        name="runner_build_output_upload",
    ),
    path(
        "runs/<uuid:run_id>/factory/artifacts/",
        factory_api.artifacts,
        name="runner_factory_artifacts",
    ),
    path(
        "runs/<uuid:run_id>/factory/artifacts/<uuid:artifact_id>/",
        factory_api.detail,
        name="runner_factory_artifact",
    ),
    path("candidates/", native_api.native_candidates, name="runner_candidates"),
    path(
        "runs/<uuid:run_id>/native/status/",
        native_api.native_status,
        name="runner_native_status",
    ),
    path(
        "runs/<uuid:run_id>/source/refresh/",
        source_api.refresh_source,
        name="runner_refresh_source",
    ),
    path(
        "runs/<uuid:run_id>/review/source/",
        review_source.review_source_view,
        name="runner_review_source",
    ),
    path(
        "runs/<uuid:run_id>/analysis/source/",
        analysis_source.analysis_source_view,
        name="runner_analysis_source",
    ),
    path(
        "runs/<uuid:run_id>/triage/source/",
        triage_source.triage_source_view,
        name="runner_triage_source",
    ),
    path(
        "runs/<uuid:run_id>/analysis/filing/",
        issue_filing.filing,
        name="runner_issue_filing",
    ),
    path(
        "runs/<uuid:run_id>/feedback/",
        review_feedback.feedback,
        name="runner_feedback",
    ),
    path("health/", operations_api.health, name="runner_health"),
    path("retention/", operations_api.retention, name="runner_retention"),
    path(
        "retention/connections/",
        operations_api.retention_connections,
        name="runner_retention_connections",
    ),
    path(
        "runs/<uuid:run_id>/retention/ack/",
        operations_api.retention_ack,
        name="runner_retention_ack",
    ),
    path(
        "runs/<uuid:run_id>/retention/workspace/",
        operations_api.retention_workspace,
        name="runner_retention_workspace",
    ),
    path(
        "runs/<uuid:run_id>/operations/<uuid:operation_id>/",
        recovery_api.operation_detail,
        name="runner_operation",
    ),
    path("controller/", recovery_api.bind_controller, name="runner_controller"),
    path(
        "runs/<uuid:run_id>/cancellation/",
        recovery_api.cancellation,
        name="runner_cancellation",
    ),
    path(
        "runs/<uuid:run_id>/contexts/<uuid:document_id>/",
        plan_api.context_detail,
        name="runner_context_detail",
    ),
    path(
        "runs/<uuid:run_id>/plans/<uuid:document_id>/",
        plan_api.plan_detail,
        name="runner_plan_document",
    ),
    path("runs/<uuid:run_id>/contexts/", plan_api.contexts, name="runner_contexts"),
    path("runs/<uuid:run_id>/plans/", plan_api.plans, name="runner_plans"),
    path("secrets/", secrets.selected_secret, name="runner_selected_secret"),
    path("gates/", gate_api.gates, name="runner_gates"),
    path("gates/report/", gate_api.report, name="runner_gate_report"),
    path(
        "configuration/", configuration_api.configuration, name="runner_configuration"
    ),
    path("identity/", api.identity, name="runner_identity"),
    path("runs/claim/", api.claim, name="runner_claim"),
    path("runs/active/", api.active, name="runner_active"),
    path("runs/<uuid:run_id>/", api.detail, name="runner_detail"),
    path("runs/<uuid:run_id>/claim/", api.recover, name="runner_recover"),
    path("runs/<uuid:run_id>/progress/", api.progress, name="runner_progress"),
    path("runs/<uuid:run_id>/artifacts/", api.artifact, name="runner_artifact"),
    path("runs/<uuid:run_id>/evidence/", api.evidence, name="runner_evidence"),
    path("runs/<uuid:run_id>/finish/", api.finish, name="runner_finish"),
]
