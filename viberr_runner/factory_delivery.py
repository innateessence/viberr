"""Current immutable review chains required before publication."""

from .delivery import DeliveryError
from .factory_contract import validate_payload
from .factory_coverage import verify_review_coverage
from .factory_generation import PublicationBaseChanged as PublicationBaseChanged
from .native_contract import digest, independent_validation
from .review_batches import REVIEW_COVERAGE_VERSION
from .factory_routing import (
    FactoryRoutingError,
    changed_paths,
    private_preview_has_security_signals,
    route,
)
from .factory_visual import (
    ProjectWebProofUnavailable,
    native_reference,
    require_project_web_proof,
    require_supported_visuals,
    require_visual_record,
)


def factory_enabled(snapshot):
    return snapshot.get("effective", {}).get("factory", {}).get("enabled") is True


def require_human_delivery(policy):
    if policy.delivery_mode != "pull_request":
        raise DeliveryError(
            "Automatic merge is disabled; a human must merge the pull request."
        )


def specification_criteria(plan, artifact, context_id):
    document = artifact.get("document") or {}
    if (
        artifact.get("id") != plan["document"].get("factory_specification_id")
        or artifact.get("digest")
        != plan["document"].get("factory_specification_digest")
        or artifact.get("presentation_only")
        or artifact.get("unavailable")
        or document.get("role") != "specification"
        or document.get("context_id") != context_id
    ):
        raise DeliveryError(
            "Factory delivery requires the plan's exact saved specification artifact."
        )
    values = document.get("payload", {}).get("criteria")
    if not isinstance(values, list) or not values or len(values) > 100:
        raise DeliveryError("Factory specification criteria are unavailable.")
    identities = [
        (
            value.get("id", f"criterion-{index + 1}")
            if isinstance(value, dict)
            else f"criterion-{index + 1}"
        )
        for index, value in enumerate(values)
    ]
    if len(set(identities)) != len(identities) or any(
        not isinstance(value, str) or not value for value in identities
    ):
        raise DeliveryError("Factory specification criterion identities are invalid.")
    return identities


def require_review_chain(records, binding, criterion_ids=(), **coverage):
    try:
        return checked_review_chain(records, binding, criterion_ids, **coverage)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DeliveryError(
            "Publication requires a complete current factory review chain."
        ) from None


def verified_detail(detail, summary=None):
    if (
        not isinstance(detail, dict)
        or detail.get("presentation_only")
        or detail.get("unavailable")
    ):
        raise DeliveryError("Factory review evidence is unavailable.")
    document = detail.get("document")
    if not isinstance(document, dict) or detail.get("digest") != digest(document):
        raise DeliveryError(
            "Factory review document digest differs from its saved identity."
        )
    if summary is not None:
        fields = (
            "id",
            "sequence",
            "digest",
            "role",
            "round",
            "context_id",
            "specification_id",
        )
        if any(detail.get(key) != summary.get(key) for key in fields):
            raise DeliveryError(
                "Factory review summary differs from its immutable detail."
            )
        if any(document.get(key) != detail.get(key) for key in fields[3:]):
            raise DeliveryError("Factory review metadata differs from its document.")
    return detail


def artifact_summaries(host):
    records, after = [], 0
    for _ in range(101):
        page = host.client.request(
            "GET",
            f"/api/v1/runner/runs/{host.run_id}/factory/artifacts/",
            query={"after": after},
        )
        entries = page.get("artifacts")
        if not isinstance(entries, list) or len(entries) > 10:
            raise DeliveryError("Factory artifact pagination is invalid.")
        sequences = [entry.get("sequence") for entry in entries]
        if any(type(value) is not int or value <= after for value in sequences):
            raise DeliveryError("Factory artifact pagination is inconsistent.")
        if sequences != sorted(set(sequences)):
            raise DeliveryError(
                "Factory artifact pagination repeats or reorders evidence."
            )
        records.extend(entries)
        if len(records) > 1000:
            raise DeliveryError(
                "Factory artifact history exceeds its bounded read limit."
            )
        if page.get("has_more") is False:
            return records
        if (
            not entries
            or page.get("has_more") is not True
            or page.get("next_after") != sequences[-1]
        ):
            raise DeliveryError("Factory artifact pagination is incomplete.")
        after = sequences[-1]
    raise DeliveryError("Factory artifact pagination did not terminate.")


def checked_review_chain(
    records,
    binding,
    criterion_ids,
    *,
    workspace=None,
    workspace_id=None,
    evidence=(),
    coverage_required=False,
):
    if not isinstance(records, list) or not records or len(records) > 1000:
        raise ValueError
    sequences = [entry["sequence"] for entry in records]
    if any(type(value) is not int or value < 1 for value in sequences):
        raise ValueError
    if len(set(sequences)) != len(sequences):
        raise ValueError
    records = sorted(records, key=lambda entry: entry["sequence"])
    builds = [entry for entry in records if entry["document"]["role"] == "build"]
    if not builds:
        raise ValueError
    build = builds[-1]
    document = build["document"]
    round_number = document["round"]
    if type(round_number) is not int or round_number < 1:
        raise ValueError
    current = {}
    for entry in records:
        value = entry["document"]
        if value["round"] == round_number:
            if value["role"] in current:
                raise ValueError
            current[value["role"]] = entry
    selected = [build]
    for role in ("checks", "routing", "decision"):
        selected.append(current[role])
    checks, routing, decision = selected[1:]
    if checks["sequence"] >= routing["sequence"]:
        raise ValueError
    required = routing["document"]["payload"]["required_reviewers"]
    allowed = {"reviewer-code", "reviewer-security", "reviewer-ux", "reviewer-ui"}
    if (
        not isinstance(required, list)
        or "reviewer-code" not in required
        or len(set(required)) != len(required)
        or not set(required) <= allowed
    ):
        raise ValueError
    surfaces = set(routing["document"]["payload"].get("surfaces", []))
    if "security" in surfaces and "reviewer-security" not in required:
        raise ValueError
    if "ui" in surfaces and not {"reviewer-ux", "reviewer-ui"} <= set(required):
        raise ValueError
    if checks["document"]["payload"]["state"] != "passed":
        raise ValueError
    current_routing = routing["document"]["payload"]
    required_visuals = require_supported_visuals(current_routing)
    if required_visuals and not {"reviewer-ux", "reviewer-ui"} <= set(required):
        raise ValueError
    if "visual_requirements" in current_routing and required_visuals:
        visual = current["visual"]
        require_visual_record(current_routing, visual["document"]["payload"], binding)
        if visual["sequence"] <= routing["sequence"]:
            raise ValueError
        selected.append(visual)
    mapping = build["document"]["payload"]["criteria"]
    if set(mapping) != set(criterion_ids) or len(mapping) != len(set(mapping)):
        raise ValueError
    batch_executions = []
    for role in required:
        reviewer = current[role]
        payload = reviewer["document"]["payload"]
        confirm_visual = (
            role == "reviewer-ui"
            and current_routing.get("confirm_no_visual_impact") is True
        )
        expected = {"verdict", "findings", "coverage"}
        if confirm_visual:
            expected.add("visual_impact")
        if (
            set(payload) - {"review_coverage"} != expected
            or payload["verdict"] != "pass"
            or payload["findings"]
            or confirm_visual
            and payload.get("visual_impact") != "none"
        ):
            raise ValueError
        coverage = payload["coverage"]
        if set(criterion_ids) != set(coverage) or len(coverage) != len(set(coverage)):
            raise ValueError
        if reviewer["sequence"] <= max(
            routing["sequence"], current.get("visual", routing)["sequence"]
        ):
            raise ValueError
        if workspace is not None:
            stages = verify_review_coverage(
                reviewer["document"],
                workspace=workspace,
                workspace_id=workspace_id,
                routing=routing,
                checks=checks,
                visual=current.get("visual"),
                evidence=evidence,
                coverage_required=coverage_required,
                criterion_ids=criterion_ids,
            )
            batch_executions.extend(
                {**stage["reference"], "session_id": stage["result"]["session_id"]}
                for stage in stages[:-1]
            )
        elif coverage_required or "review_coverage" in payload:
            raise ValueError
        selected.append(reviewer)
    for entry in selected:
        value = entry["document"]
        if any(value.get(key) != expected for key, expected in binding.items()):
            raise ValueError
        if entry is not build and entry["sequence"] <= build["sequence"]:
            raise ValueError
    agents = [build, decision] + [current[role] for role in required]
    for field in ("session_id", "operation_id", "intent_id", "result_id"):
        identities = [entry["document"]["execution"][field] for entry in agents] + [
            execution[field] for execution in batch_executions
        ]
        if any(not value for value in identities) or len(set(identities)) != len(
            identities
        ):
            raise ValueError
    decision_payload = decision["document"]["payload"]
    validate_payload("decision", decision_payload)
    required_ids = {
        entry["id"]
        for entry in selected
        if entry is not build and entry is not decision
    }
    if (
        decision_payload["verdict"] != "ready"
        or set(decision_payload["artifact_ids"]) != required_ids
        or len(decision_payload["artifact_ids"]) != len(required_ids)
        or any(
            entry["sequence"] >= decision["sequence"]
            for entry in selected
            if entry is not decision
        )
    ):
        raise ValueError
    return {
        "decision_id": decision["id"],
        "round": round_number,
        "required_reviewers": required,
        **(
            {"pending_verification": decision_payload["pending_verification"]}
            if "pending_verification" in decision_payload
            else {}
        ),
    }


def factory_delivery_barrier(host):
    require_human_delivery(host.policy)
    snapshot = getattr(host, "snapshot", {})
    if not factory_enabled(snapshot):
        return None
    context = host.native["context"]
    workspace = host.native["candidate"]["workspace"]
    run = host.client.request("GET", f"/api/v1/runner/runs/{host.run_id}/")["run"]
    plan_id = run["plan_reference"]
    plan = host.client.request(
        "GET", f"/api/v1/runner/runs/{host.run_id}/plans/{plan_id}/"
    )
    plan = verified_detail(plan.get("plan", plan))
    if plan.get("id") != plan_id:
        raise DeliveryError(
            "Factory publication plan differs from the current saved plan."
        )
    specification_id = plan["document"].get("factory_specification_id")
    if not specification_id or plan.get("presentation_only") or plan.get("unavailable"):
        raise DeliveryError("Factory publication specification is unavailable.")
    specification = verified_detail(
        host.client.request(
            "GET",
            f"/api/v1/runner/runs/{host.run_id}/factory/artifacts/{specification_id}/",
        )["artifact"]
    )
    criterion_ids = specification_criteria(plan, specification, context["id"])
    summaries = artifact_summaries(host)
    builds = [entry for entry in summaries if entry.get("role") == "build"]
    if not builds:
        raise DeliveryError("Factory publication has no saved build artifact.")
    round_number = builds[-1]["round"]
    selected = {}
    for entry in summaries:
        if entry.get("round") == round_number:
            selected[entry["role"]] = entry
    records = []
    for entry in selected.values():
        detail = host.client.request(
            "GET", f"/api/v1/runner/runs/{host.run_id}/factory/artifacts/{entry['id']}/"
        )["artifact"]
        records.append(verified_detail(detail, entry))
    binding = {
        "run_id": host.run_id,
        "context_id": context["id"],
        "context_digest": context["digest"],
        "specification_id": plan_id,
        "specification_digest": plan["digest"],
        "source_digest": host.native["candidate"]["source_digest"],
        "tree_sha": workspace["tree_sha"],
        "base_sha": workspace["base_revision"],
        "head_sha": workspace["commit_sha"],
        "configuration_digest": digest(snapshot),
    }
    coverage_required = (
        snapshot.get("factory_review_coverage_version") == REVIEW_COVERAGE_VERSION
    )
    if not coverage_required:
        return require_review_chain(records, binding, criterion_ids)
    from .factory_reviews import (
        FactoryReviewError,
        current_review_plan,
        local_review_evidence,
    )

    try:
        current_review_plan(host)
    except FactoryReviewError as exc:
        raise DeliveryError(str(exc)) from None
    return require_review_chain(
        records,
        binding,
        criterion_ids,
        workspace=host.native["candidate"],
        workspace_id=host.native["workspace_id"],
        evidence=local_review_evidence(host),
        coverage_required=True,
    )


def expected_routing(snapshot, intake, workspace, previous):
    if intake.get("verdict") != "accept":
        raise DeliveryError("Factory publication requires its saved accepted intake.")
    try:
        paths = workspace.get("factory_paths")
        if changed_paths(paths) != paths:
            raise FactoryRoutingError("Factory paths must be canonical and sorted.")
        if (
            snapshot.get("factory_review_evidence_version") == 2
            and "factory_visual_paths" not in workspace
        ):
            raise FactoryRoutingError(
                "Factory routing lacks its inspected visual path inventory."
            )
        return route(
            snapshot["effective"]["factory"],
            intake,
            paths,
            previous=previous,
            visual_paths=workspace.get("factory_visual_paths"),
            legacy="factory_visual_paths" not in workspace,
            project_setup=snapshot.get("project_setup_version") == 1,
        )
    except FactoryRoutingError as exc:
        raise DeliveryError(str(exc)) from None


def require_project_review_configuration(snapshot):
    factory = snapshot.get("effective", {}).get("factory", {})
    if factory.get("enabled") is True:
        return
    if (
        factory.get("enabled") is not False
        or snapshot.get("fix_intent") != "private"
        or snapshot.get("require_independent_review") is not False
    ):
        raise DeliveryError(
            "This Automatic fix requires configured independent project review."
        )


def require_private_project_preview(snapshot, intake, workspace):
    from .factory_visual import require_workspace_platform_verification

    if (
        snapshot.get("fix_intent") != "private"
        or snapshot.get("effective", {}).get("factory", {}).get("enabled") is not False
        or snapshot.get("require_independent_review") is not False
        or type(snapshot.get("project_setup_version")) is not int
        or snapshot["project_setup_version"] != 1
    ):
        raise DeliveryError(
            "A private project preview requires an explicitly unreviewed private claim."
        )
    if "factory_platforms" not in workspace or "factory_visual_paths" not in workspace:
        raise DeliveryError(
            "The private candidate lacks the required platform and visual inspection."
        )
    try:
        require_workspace_platform_verification(workspace, None, project_setup=True)
        routing = expected_routing(snapshot, intake, workspace, None)
        security = private_preview_has_security_signals(
            snapshot["effective"]["factory"], intake, workspace["factory_paths"]
        )
        if require_supported_visuals(routing) or security or routing["protected_paths"]:
            raise DeliveryError(
                "The private candidate requires configured visual or security review."
            )
    except ValueError as exc:
        raise DeliveryError(str(exc)) from None


def validate_routing(snapshot, records, round_number, context_id, evidence):
    intakes = {
        entry["document"]["context_id"]: entry["document"]["payload"]
        for entry in records
        if entry["document"]["role"] == "intake"
    }
    previous = None
    previous_context = None
    found_current = False
    routes = [
        entry["document"] for entry in records if entry["document"]["role"] == "routing"
    ]
    for document in routes:
        if document["round"] > round_number:
            continue
        attestations = [
            entry["payload"]
            for entry in evidence
            if entry["kind"] == "native_workspace"
            and entry["payload"].get("context_id") == document["context_id"]
            and entry["payload"].get("context_digest") == document["context_digest"]
            and entry["payload"].get("source_digest") == document["source_digest"]
            and entry["payload"].get("workspace", {}).get("tree_sha")
            == document["tree_sha"]
            and entry["payload"].get("workspace", {}).get("base_revision")
            == document["base_sha"]
            and entry["payload"].get("workspace", {}).get("commit_sha")
            == document["head_sha"]
        ]
        if not attestations or "factory_paths" not in attestations[-1]:
            raise DeliveryError(
                "Factory routing lacks its attested changed-path inventory."
            )
        expected = expected_routing(
            snapshot,
            intakes.get(document["context_id"], {}),
            attestations[-1],
            (
                previous
                if previous_context == document["context_id"]
                or "factory_visual_paths" in attestations[-1]
                else None
            ),
        )
        if expected != document["payload"] or expected["protected_paths"]:
            raise DeliveryError(
                "Factory routing differs from its trusted configuration and inspected paths."
            )
        if snapshot.get("project_setup_version") == 1:
            try:
                require_project_web_proof(snapshot, expected)
            except ProjectWebProofUnavailable as exc:
                raise DeliveryError(str(exc)) from None
        previous = expected
        previous_context = document["context_id"]
        found_current |= (
            document["context_id"] == context_id and document["round"] == round_number
        )
    if not found_current:
        raise DeliveryError("Factory publication requires its current trusted routing.")


def checked_factory_workspace(
    snapshot, plan, context, workspace, records, evidence, run_id
):
    if not factory_enabled(snapshot):
        return None
    if not plan or not records or len(records) > 1000 or len(evidence) > 2000:
        raise DeliveryError(
            "Publication requires its current saved factory specification."
        )
    records = sorted(records, key=lambda entry: entry["sequence"])
    specification_id = plan["document"].get("factory_specification_id")
    specification = next(
        (entry for entry in records if entry["id"] == specification_id), None
    )
    if specification is None:
        raise DeliveryError(
            "Publication requires its current saved factory specification."
        )
    for entry in [plan, *records]:
        if (
            entry.get("presentation_only")
            or entry.get("unavailable")
            or digest(entry["document"]) != entry["digest"]
        ):
            raise DeliveryError(
                "Factory publication evidence differs from its immutable document digest."
            )
    coverage_required = (
        snapshot.get("factory_review_coverage_version") == REVIEW_COVERAGE_VERSION
    )
    sources = [
        entry
        for entry in evidence
        if entry["kind"] == "native_workspace"
        and entry["payload"].get("context_id") == context["id"]
        and entry["payload"].get("context_digest") == context["digest"]
        and (coverage_required or entry["payload"].get("workspace") == workspace)
    ]
    if not sources or sources[-1]["payload"].get("workspace") != workspace:
        raise DeliveryError(
            "Factory publication requires its current inspected workspace."
        )
    source = sources[-1]["payload"]
    binding = {
        "run_id": run_id,
        "context_id": context["id"],
        "context_digest": context["digest"],
        "specification_id": plan["id"],
        "specification_digest": plan["digest"],
        "source_digest": source["source_digest"],
        "tree_sha": workspace["tree_sha"],
        "base_sha": workspace["base_revision"],
        "head_sha": workspace["commit_sha"],
        "configuration_digest": digest(snapshot),
    }
    try:
        criterion_ids = specification_criteria(plan, specification, context["id"])
        result = require_review_chain(
            records,
            binding,
            criterion_ids,
            workspace=source,
            workspace_id=sources[-1].get("operation_id"),
            evidence=evidence,
            coverage_required=coverage_required,
        )
    except DeliveryError as exc:
        raise DeliveryError(str(exc)) from None
    validate_routing(snapshot, records, result["round"], context["id"], evidence)
    checks = next(
        entry
        for entry in reversed(records)
        if entry["document"]["role"] == "checks"
        and entry["document"]["round"] == result["round"]
    )
    receipt_id = checks["document"]["payload"]["validation_id"]
    receipts = [
        entry
        for entry in evidence
        if entry["kind"] == "native_validation"
        and entry["payload"].get("source_digest") == binding["source_digest"]
        and entry["payload"].get("tree_sha") == binding["tree_sha"]
    ]
    if (
        not receipts
        or str(receipts[-1]["operation_id"]) != receipt_id
        or not independent_validation(receipts[-1]["payload"])
        or any(
            receipts[-1]["payload"].get(key) != value
            for key, value in {
                "state": "passed",
                "source_digest": binding["source_digest"],
                "tree_sha": binding["tree_sha"],
                "run_id": run_id,
            }.items()
        )
    ):
        raise DeliveryError(
            "Factory checks lack their current independent validation receipt."
        )
    visual = next(
        (
            entry["document"]["payload"]
            for entry in records
            if entry["document"]["role"] == "visual"
            and entry["document"]["round"] == result["round"]
            and entry["document"]["context_id"] == context["id"]
        ),
        {},
    )
    if "native" in visual:
        try:
            if visual["native"] != native_reference(receipts[-1]["payload"], binding):
                raise ValueError(
                    "Native visual proof differs from the protected validation result."
                )
        except ValueError as exc:
            raise DeliveryError(str(exc)) from None
    return result
