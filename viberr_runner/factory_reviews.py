"""Current-candidate gates, routed reviews and non-authorizing decisions."""

from copy import deepcopy
from dataclasses import asdict
import hashlib
from pathlib import Path
from uuid import uuid4

from .factory_contract import (
    REVIEW_RESULT_FIELDS,
    FactoryContractError,
    combine_review_reports,
    criteria,
    validate_payload,
)
from .factory_coverage import (
    FactoryCoverageError,
    require_review_operation_capacity,
    review_inputs_digest,
    verify_review_coverage,
)
from .factory_routing import (
    FactoryRoutingError,
    changed_paths,
    content_visual_kinds,
    factory_progress_stage,
    inspectable_visual_path,
    require_route_capabilities,
    route,
    visual_requirements,
)
from .factory_visual import (
    ProjectWebProofUnavailable,
    VisualEvidenceError,
    native_reference,
    require_project_web_proof,
    require_supported_visuals,
    require_visual_record,
)
from .native_contract import (
    canonical,
    digest,
    independent_validation,
    receipt_summary,
    validate_execution_identity,
)
from .native_sessions import NativeSessionError
from .native_validation import CandidateSource
from .native_workspace import read_review_manifest
from .recovery import ReconciliationRequired
from .review_batches import (
    MAX_REVIEW_MANIFEST_BYTES,
    REVIEW_COVERAGE_VERSION,
    ReviewBatchError,
    plan_review,
    require_review_checkout,
    review_plan_summary,
)
from .workspaces import git


class FactoryReviewError(NativeSessionError):
    pass


MAX_SYNTHESIS_PATCH_BYTES = 224 * 1024


def synthesis_sections(plan, reports, source):
    related = {path for report in reports for path in report["references"]}
    outside_change = related - set(plan.paths)
    if outside_change:
        from viberr_executor.artifacts import unpack

        if outside_change - set(unpack(source.archive)):
            raise FactoryReviewError(
                "A synthesis reference is missing from the inspected candidate and its changed paths."
            )
    indexed = {}
    required = set()
    for file in plan.manifest["files"]:
        endpoints = {file["old_path"], file["new_path"]}
        for index, section in enumerate(file["sections"]):
            identity = section["id"]
            indexed[identity] = (file, section)
            if file["old_path"] and (
                file["status"] in {"D", "R"}
                or endpoints & related
                or index == 0
                and file["old_mode"] != file["new_mode"]
            ):
                required.add(identity)

    def collect(identities, *, retain_removals=False):
        rows = []
        selected_bytes = 0
        for batch in plan.batches:
            patch = batch.diff["patch"].encode()
            offset = 0
            for identity in batch.descriptor["sections"]:
                file, section = indexed[identity]
                end = offset + section["size"]
                content = patch[offset:end]
                offset = end
                _, hunk_header, hunk_body = content.partition(b"\n@@ ")
                removed_lines = hunk_header and b"\n-" in hunk_body
                if identity in identities or retain_removals and removed_lines:
                    selected_bytes += section["size"]
                    if selected_bytes > MAX_SYNTHESIS_PATCH_BYTES:
                        raise FactoryReviewError(
                            "Required prior source sections exceed the cross-batch synthesis limit."
                        )
                    if hashlib.sha256(content).hexdigest() != section["digest"]:
                        raise FactoryReviewError(
                            "Synthesis evidence differs from its verified patch section."
                        )
                    rows.append(
                        {
                            "batch": batch.descriptor["number"],
                            "section": identity,
                            "old_path": file["old_path"],
                            "new_path": file["new_path"],
                            "old_range": section["old_range"],
                            "new_range": section["new_range"],
                            "patch": content.decode(),
                        }
                    )
            if offset != len(patch):
                raise FactoryReviewError(
                    "Synthesis batch differs from its verified patch sections."
                )
        return rows

    if (
        sum(section["size"] for _, section in indexed.values())
        <= MAX_SYNTHESIS_PATCH_BYTES
    ):
        complete = collect(indexed)
        if len(canonical(complete)) <= MAX_SYNTHESIS_PATCH_BYTES:
            return complete
    sections = collect(required, retain_removals=True)
    if len(canonical(sections)) > MAX_SYNTHESIS_PATCH_BYTES:
        raise FactoryReviewError(
            "Required prior source sections exceed the cross-batch synthesis limit."
        )
    return sections


def coverage_enabled(snapshot):
    return snapshot.get("factory_review_coverage_version") == REVIEW_COVERAGE_VERSION


def require_current_review_source(host, commit_sha, tree_sha):
    workspace = host.native["candidate"]["workspace"]
    if workspace["commit_sha"] != commit_sha or workspace["tree_sha"] != tree_sha:
        raise FactoryReviewError(
            "Current checkout differs from the factory review candidate."
        )
    try:
        require_review_checkout(host.workspace().checkout, commit_sha, tree_sha)
    except ReviewBatchError as exc:
        raise FactoryReviewError(str(exc)) from None


def current_review_plan(host, *, check_checkout=True):
    candidate = host.native["candidate"]
    workspace = candidate["workspace"]
    if check_checkout:
        require_current_review_source(
            host, workspace["commit_sha"], workspace["tree_sha"]
        )
    checkout = host.workspace().checkout
    key = (
        host.run_id,
        checkout,
        workspace["base_revision"],
        workspace["commit_sha"],
        workspace["tree_sha"],
    )
    cached = getattr(host, "_factory_review_plan", None)
    try:
        if cached is not None and cached[0] == key:
            plan, summary, encoded = cached[1:]
        else:
            plan = plan_review(checkout, key[2], key[3], tree_sha=key[4])
            summary, encoded = review_plan_summary(plan.manifest), canonical(
                plan.manifest
            )
        retained = read_review_manifest(
            host.workspace(), candidate["agent_intent_id"], MAX_REVIEW_MANIFEST_BYTES
        )
    except ReviewBatchError as exc:
        raise FactoryReviewError(
            "Required candidate review manifest is unavailable: " + str(exc)
        ) from None
    except OSError:
        raise FactoryReviewError(
            "Required candidate review manifest cannot be read."
        ) from None
    if (
        candidate.get("review_plan") != summary
        or candidate.get("factory_paths") != list(plan.paths)
        or retained != encoded
    ):
        raise FactoryReviewError(
            "Factory review manifest differs from the frozen candidate plan."
        )
    host._factory_review_plan = (key, plan, summary, encoded)
    return plan


def local_review_evidence(host):
    records = [
        entry
        for entry in host.native.get("metadata", {}).values()
        if entry.get("acknowledged")
        and entry["kind"] in {"native_intent", "native_agent"}
    ]
    results = {}
    for entry in records:
        if entry["kind"] == "native_agent":
            results.setdefault(entry["payload"]["intent_id"], []).append(entry)
    refs = [entry for entry in records if entry["kind"] == "native_intent"]

    def started_at(intent):
        matched = results.get(intent["operation_id"], [])
        return (
            matched[0]["payload"]["receipt"]["started_at"] if matched else float("inf")
        )

    evidence = []
    for intent in sorted(refs, key=started_at):
        evidence.append(intent)
        evidence.extend(results.get(intent["operation_id"], []))
    return evidence


def collect_factory_changes(checkout, base_sha, head_sha):
    inventory = git(
        [
            "--no-replace-objects",
            "diff",
            "--no-renames",
            "--name-status",
            "-z",
            base_sha,
            head_sha,
            "--",
        ],
        checkout,
    )
    fields = inventory.split("\x00")
    if fields[-1] != "":
        raise FactoryReviewError("Changed-path inventory is incomplete.")
    fields.pop()
    if len(fields) % 2 or any(
        status not in {"A", "D", "M", "T"} for status in fields[::2]
    ):
        raise FactoryReviewError("Changed-path inventory has an unexpected status.")
    return list(zip(fields[::2], fields[1::2], strict=True))


def collect_factory_paths(checkout, base_sha, head_sha):
    changes = collect_factory_changes(checkout, base_sha, head_sha)
    try:
        return changed_paths([path for _, path in changes])
    except FactoryRoutingError as exc:
        raise FactoryReviewError(str(exc)) from None


def collect_visual_paths(checkout, base_sha, source, paths, *, platform_aware=True):
    from viberr_executor.artifacts import unpack

    if not any(map(inspectable_visual_path, paths)):
        return {}
    base = CandidateSource.from_git(checkout, base_sha)
    return content_visual_kinds(
        paths,
        unpack(base.archive),
        unpack(source.archive),
        platform_aware=platform_aware,
    )


class FactoryReviewLoop:
    def __init__(self, factory):
        self.factory = factory
        self.host = factory.host
        self.state = factory.state

    @property
    def round(self):
        number = self.state.get("round")
        if type(number) is not int or number < 1:
            raise FactoryReviewError("Factory round is missing or invalid.")
        return number

    def key(self, role):
        return f"{role}:{self.round}"

    def source(self):
        candidate = self.host.native["candidate"]
        checkout = self.host.workspace().checkout
        commit = candidate["workspace"]["commit_sha"]
        use_coverage = coverage_enabled(self.host.snapshot)
        key = (self.host.run_id, checkout, commit, candidate["source_digest"])
        cached = (
            getattr(self.host, "_factory_review_source", None) if use_coverage else None
        )
        if cached is not None and cached[0] == key:
            return cached[1]
        source = CandidateSource.from_git(checkout, commit)
        if source.digest != candidate["source_digest"]:
            raise FactoryReviewError("Factory candidate changed after import.")
        if use_coverage:
            self.host._factory_review_source = (key, source)
        return source

    def artifact(self, role):
        saved = self.state.get("artifacts", {}).get(self.key(role))
        if saved is None:
            return None
        self.checked(saved, role)
        return saved

    def checked(self, saved, role):
        source = self.source()
        context, plan = self.host.native["context"], self.host.native["plan"]
        expected = {
            "run_id": self.host.run_id,
            "role": role,
            "round": self.round,
            "source_digest": source.digest,
            "tree_sha": source.tree_sha,
            "head_sha": source.commit_sha,
            "base_sha": self.host.native["candidate"]["workspace"]["base_revision"],
            "context_id": context["id"],
            "context_digest": context["digest"],
            "specification_id": plan["id"],
            "specification_digest": plan["digest"],
            "configuration_digest": digest(self.host.snapshot),
        }
        document = saved.get("document") if isinstance(saved, dict) else None
        if not isinstance(document, dict) or any(
            document.get(key) != value for key, value in expected.items()
        ):
            raise FactoryReviewError(
                "Factory evidence belongs to another candidate or round."
            )
        if coverage_enabled(self.host.snapshot) and saved.get("digest") != digest(
            document
        ):
            raise FactoryReviewError(
                "Factory evidence differs from its frozen document digest."
            )
        try:
            validate_payload(role, document.get("payload"))
        except FactoryContractError as exc:
            raise FactoryReviewError(str(exc)) from None
        payload = document["payload"]
        payload_fields = None
        if role.startswith("reviewer-"):
            payload_fields = REVIEW_RESULT_FIELDS | (
                {"review_coverage"} & payload.keys()
            )
            if (
                self.host.snapshot.get("project_setup_version") == 1
                and role == "reviewer-ui"
                and payload["verdict"] == "pass"
            ):
                routing = self.artifact("routing")
                if routing is None:
                    raise FactoryReviewError(
                        "UI review requires the current candidate routing."
                    )
                if (
                    routing["document"]["payload"].get("confirm_no_visual_impact")
                    is True
                ):
                    if payload.get("visual_impact") != "none":
                        raise FactoryReviewError(
                            "The required UI review must confirm the tested candidate has no visual impact."
                        )
                    payload_fields.add("visual_impact")
            if any(
                set(finding) != {"id", "summary", "evidence", "criterion_ids"}
                for finding in payload["findings"]
            ):
                raise FactoryReviewError(
                    "Review findings must use the exact result schema."
                )
        if payload_fields is not None and set(payload) != payload_fields:
            raise FactoryReviewError("Factory role must use the exact result schema.")
        return document["payload"]

    def candidate_imported(self, source):
        key = self.key("build")
        data = self.state.get("roles", {}).get(key, {})
        if not data.get("successful") or not data.get("execution"):
            raise FactoryReviewError(
                "Imported factory candidate lacks its builder receipt."
            )
        candidate = self.host.native["candidate"]
        if candidate.get("agent_intent_id") != data.get("intent_id") or candidate.get(
            "export_digest"
        ) != data.get("export_digest"):
            raise FactoryReviewError(
                "Imported factory candidate differs from its builder receipt."
            )
        mapping = data["role_result"]["criteria"]
        if "retained_fix" in self.host.snapshot and not isinstance(mapping, dict):
            raise FactoryReviewError(
                "Retained build attestation requires concrete evidence for every criterion."
            )
        if not isinstance(mapping, (list, dict)) or any(
            not isinstance(key, str) for key in mapping
        ):
            raise FactoryReviewError(
                "Builder must map every saved specification criterion."
            )
        if set(mapping) != self.criterion_ids() or len(mapping) != len(set(mapping)):
            raise FactoryReviewError(
                "Builder must map every saved specification criterion."
            )
        if isinstance(mapping, dict) and any(
            not isinstance(value, str) or not value.strip()
            for value in mapping.values()
        ):
            raise FactoryReviewError(
                "Builder criterion mappings must explain the implemented changes."
            )
        if self.artifact("build") is None:
            self.factory.save_artifact(
                "build",
                data["role_result"],
                key=key,
                execution=data["execution"],
                source=source,
            )
        self.state["stage"] = "awaiting-gate"
        self.host.save()

    def validated(self, observed):
        state = observed.get("state")
        if state not in {"passed", "failed"}:
            raise FactoryReviewError("Record a terminal independent check result.")
        if self.artifact("build") is None:
            raise FactoryReviewError("Checks lack their imported builder artifact.")
        validation = self.host.native.get("validation", {})
        result_id = validation.get("result_id")
        if not result_id:
            raise FactoryReviewError("Checks lack their protected validation receipt.")
        if state == "passed" and not independent_validation(
            validation.get("session", {})
        ):
            raise FactoryReviewError("Builder checks cannot authorize review.")
        self.factory.save_artifact(
            "checks",
            {"validation_id": result_id, "state": state},
            key=self.key("checks"),
            source=self.source(),
        )
        if state != "passed":
            from .native_candidate import validation_diagnostic

            return self.repair(
                "checks", validation_diagnostic(self.host, observed, log_limit=16000)
            )
        self.state["stage"] = "review"
        self.host.native["phase"] = "factory"
        self.host.save()
        return "continue"

    def repair(self, reason, diagnostics):
        if "retained_fix" in self.host.snapshot:
            raise FactoryReviewError(
                "The retained candidate did not pass fresh checks or review."
            )
        from .factory_recovery import FactoryRecovery

        if reason == "checks":
            saved = self.artifact("checks")
            native = self.host.native
            if native["candidate"].get("missing_automatic_inputs"):
                reference = {"workspace_id": native["workspace_id"]}
            else:
                reference = {
                    "validation_id": native.get("validation", {}).get("result_id")
                }
            if saved is None or saved["document"]["payload"] != {
                **reference,
                "state": "failed",
            }:
                raise FactoryReviewError(
                    "Factory repair requires the actual failed check artifact."
                )
            records = [saved]
        elif reason == "reviews":
            routing = self.routing()
            checks = self.require_gate()
            records = [checks, self.artifact("routing")]
            visual = self.saved_visual(routing)
            if visual is not None:
                records.append(visual)
            verdicts = []
            for role in routing["required_reviewers"]:
                saved = self.artifact(role)
                if saved is None:
                    raise FactoryReviewError(
                        "Factory repair requires every current routed review."
                    )
                verdicts.append(
                    self.checked_review(saved, role, checks=checks, visual=visual)[
                        "verdict"
                    ]
                )
                records.append(saved)
            if "changes" not in verdicts or "blocked" in verdicts:
                raise FactoryReviewError(
                    "Factory repair requires concrete current review changes."
                )
        else:
            raise FactoryReviewError(
                "Choose an actual failed check or review repair trigger."
            )
        self.state["repair_trigger"] = {
            "reason": reason,
            "round": self.round,
            "artifact_ids": [record["id"] for record in records if record is not None],
            "source_digest": self.source().digest,
            "specification_id": self.host.native["plan"]["id"],
            "specification_digest": self.host.native["plan"]["digest"],
        }
        self.host.save()
        return FactoryRecovery(self.host, self.state).repair(reason, diagnostics)

    def missing_verification_inputs(self, diagnostics):
        if self.artifact("build") is None:
            raise FactoryReviewError(
                "Missing verification inputs require an imported builder artifact."
            )
        self.factory.save_artifact(
            "checks",
            {"workspace_id": self.host.native["workspace_id"], "state": "failed"},
            key=self.key("checks"),
            source=self.source(),
        )
        return self.repair("checks", diagnostics)

    def step(self):
        stage = self.state.get("stage")
        if stage == "build":
            return self.build()
        if stage == "review":
            return self.review()
        if stage == "decision":
            return self.decision()
        raise FactoryReviewError(
            "Factory review stage cannot advance without its gate."
        )

    def build(self):
        result = self.factory.run_role(
            "build",
            key=self.key("build"),
            payload={
                "specification": self.factory.specification_payload(),
                "specification_plan": self.host.native["plan"]["document"],
                "criterion_ids": sorted(self.criterion_ids()),
                "diagnostics": self.host.native.get("repair_diagnostic", ""),
            },
        )
        if result is None:
            return "running"
        if result.get("build_complete") is not True:
            raise FactoryReviewError(
                "Builder did not return its protected candidate export."
            )
        self.host.native["agent"] = deepcopy(self.state["roles"][self.key("build")])
        self.host.native["phase"] = "import_candidate"
        self.state["stage"] = "awaiting-gate"
        self.host.save()
        return "continue"

    def routing(self):
        project_setup = self.host.snapshot.get("project_setup_version") == 1
        unavailable = {"unknown", "web"} if project_setup else {"unknown"}
        saved = self.artifact("routing")
        if saved is not None:
            routing = saved["document"]["payload"]
            if not unavailable.intersection(visual_requirements(routing)):
                require_route_capabilities(
                    routing,
                    self.host.executor.capabilities(),
                    **({"project_setup": True} if project_setup else {}),
                )
            return routing
        source = self.source()
        candidate = self.host.native["candidate"]
        paths = candidate.get("factory_paths")
        legacy = "factory_visual_paths" not in candidate
        if legacy and self.host.snapshot.get("factory_review_evidence_version") == 2:
            raise FactoryReviewError(
                "Factory routing lacks its inspected visual path inventory."
            )
        try:
            if paths != changed_paths(paths):
                raise FactoryRoutingError("Factory path attestation must be canonical.")
        except FactoryRoutingError as exc:
            raise FactoryReviewError(str(exc)) from None
        intake = (
            self.state.get("artifacts", {})
            .get("intake", {})
            .get("document", {})
            .get("payload")
        )
        if not isinstance(intake, dict) or intake.get("verdict") != "accept":
            raise FactoryReviewError(
                "Review routing requires the saved accepted intake."
            )
        configuration = self.host.snapshot["effective"]["factory"]
        previous = self.state.get("previous_routing")
        for number in range(self.round - 1, 0, -1):
            saved = self.state.get("artifacts", {}).get(f"routing:{number}")
            if saved is not None:
                previous = saved["document"]["payload"]
                break
        try:
            routing = route(
                configuration,
                intake,
                paths,
                previous=previous,
                visual_paths=candidate.get("factory_visual_paths"),
                legacy=legacy,
                project_setup=project_setup,
            )
        except FactoryRoutingError as exc:
            raise FactoryReviewError(str(exc)) from None
        if routing["protected_paths"]:
            raise FactoryReviewError(
                "Candidate changes protected validation or runtime policy paths."
            )
        self.factory.save_artifact(
            "routing", routing, key=self.key("routing"), source=source
        )
        if not unavailable.intersection(visual_requirements(routing)):
            require_route_capabilities(
                routing,
                self.host.executor.capabilities(),
                **({"project_setup": True} if project_setup else {}),
            )
        return routing

    def require_gate(self):
        checks = self.artifact("checks")
        if checks is None or checks["document"]["payload"]["state"] != "passed":
            raise FactoryReviewError(
                "Reviews require passing independent checks for this candidate."
            )
        validation = self.host.native.get("validation", {})
        if not validation.get("evidence"):
            raise FactoryReviewError("Passing checks lack native validation evidence.")
        session = validation.get("session", {})
        source = self.source()
        if (
            not independent_validation(session)
            or checks["document"]["payload"]["validation_id"]
            != validation.get("result_id")
            or any(
                session.get(key) != value
                for key, value in {
                    "run_id": self.host.run_id,
                    "source_digest": source.digest,
                    "tree_sha": source.tree_sha,
                }.items()
            )
        ):
            raise FactoryReviewError(
                "Passing checks differ from the current protected validation receipt."
            )
        return checks

    def candidate_diff(self):
        source = self.source()
        base = self.host.native["candidate"]["workspace"]["base_revision"]
        result = git(
            [
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--unified=3",
                base,
                source.commit_sha,
                "--",
            ],
            self.host.workspace().checkout,
        )
        if len(result.encode()) > 128 * 1024:
            raise FactoryReviewError(
                "Candidate diff exceeds the complete review input limit."
            )
        return {"base_sha": base, "head_sha": source.commit_sha, "patch": result}

    def criterion_ids(self):
        specification = (
            self.state.get("artifacts", {})
            .get("specification", {})
            .get("document", {})
            .get("payload", {})
        )
        try:
            return set(criteria(specification.get("criteria")))
        except FactoryContractError as exc:
            raise FactoryReviewError(str(exc)) from None

    def capture_visual(self, routing, source):
        required = require_supported_visuals(routing)
        require_project_web_proof(self.host.snapshot, routing)
        candidate = self.artifact("routing")["document"]
        capture = {}
        if "native" in required:
            capture["native"] = native_reference(
                self.host.native["validation"].get("automatic_result"),
                candidate,
                client=self.host.executor,
            )
        if "web" in required:
            if "visual_requirements" in routing:
                from viberr_executor.artifacts import unpack

                if "viberr_app/settings.py" not in unpack(source.archive):
                    raise VisualEvidenceError(
                        "Required web visual proof is unavailable because the worker has no supported browser harness for this project."
                    )
            browser = FactoryBrowserCapture(self.host, self.state).step(source)
            if browser is None:
                return None
            capture["web"] = browser
        return capture

    def saved_visual(self, routing, *, capture=None, source=None):
        required = require_supported_visuals(routing)
        if not required or "visual_requirements" not in routing:
            return None
        record = self.artifact("visual")
        if capture is not None:
            payload = {}
            if "web" in capture:
                payload["web"] = {
                    name: capture["web"][name]
                    for name in (
                        "receipt",
                        "archive_digest",
                        "report_digest",
                        "source_binding",
                        "worker_binding",
                    )
                }
            if "native" in capture:
                payload["native"] = capture["native"]
            require_visual_record(
                routing, payload, self.artifact("routing")["document"]
            )
            if record is None:
                return self.factory.save_artifact(
                    "visual", payload, key=self.key("visual"), source=source
                )
            if record["document"]["payload"] != payload:
                raise VisualEvidenceError(
                    "Current visual proof differs from the original candidate capture."
                )
        if record is not None:
            require_visual_record(
                routing, record["document"]["payload"], record["document"]
            )
            return record
        raise VisualEvidenceError(
            "Required visual proof is missing for the current candidate."
        )

    def review_payload(self, role, checks, routing, visual, capture):
        browser = capture.get("web")
        inspect_visual = role in {"reviewer-ux", "reviewer-ui"}
        return {
            "specification": self.factory.specification_payload(),
            "specification_plan": self.host.native["plan"]["document"],
            "validation_evidence": self.host.native["validation"]["evidence"],
            "build": self.artifact("build"),
            "checks": checks,
            "routing": routing,
            **({"visual": visual} if visual is not None else {}),
            "browser_capture": (
                {name: browser[name] for name in ("operation_id", "archive_digest")}
                if browser and inspect_visual
                else None
            ),
            "browser_receipts": browser["receipts"] if browser else [],
            **(
                {"native_capture": capture["native"]}
                if inspect_visual and "native" in capture
                else {}
            ),
        }

    def review_dispatch_guard(self, source, plan):
        require_current_review_source(self.host, source.commit_sha, source.tree_sha)
        if self.host.native["candidate"]["source_digest"] != source.digest:
            raise FactoryReviewError(
                "Factory candidate changed before review dispatch."
            )
        self.require_gate()
        try:
            self.saved_visual(self.routing())
        except VisualEvidenceError as exc:
            raise FactoryReviewError(str(exc)) from None
        if (
            current_review_plan(self.host, check_checkout=False).manifest
            != plan.manifest
        ):
            raise FactoryReviewError(
                "Factory batch plan changed before review dispatch."
            )

    def wait_for_review_operation(self, *, decision=False):
        operations = self.state.get("recovery", {}).get("operations", {})
        active = [
            (identity, operation)
            for identity, operation in operations.items()
            if operation["state"] in {"dispatching", "running"}
            and operation["binding"]["round"] == self.round
            and (
                operation["binding"]["role"] == "decision"
                if decision
                else (operation["binding"].get("binding") or {}).get("review_stage")
                is not None
            )
        ]
        if not active:
            return False
        if len(active) != 1:
            raise ReconciliationRequired(
                "Factory review has more than one active operation."
            )
        identity, operation = active[0]
        observed = self.host.executor.status(identity)
        if observed.get("state") != "running":
            return False
        role = operation["binding"]["role"]
        self.factory.require_role_registration(role, self.host.executor.capabilities())
        self.factory.recovery().observe_role(identity, observed)
        self.host.status(
            factory_progress_stage(role),
            factory_role=role,
            detail="Factory role is running.",
        )
        return True

    def staged_reviewer(self, role, payload, plan, source, visual):
        routing = self.artifact("routing")
        checks = payload["checks"]
        candidate = self.host.native["candidate"]
        summary = candidate["review_plan"]
        binding = {**routing["document"], "role": role}
        common = {
            "plan_digest": summary["manifest_digest"],
            "inputs_digest": review_inputs_digest(
                binding,
                workspace_id=self.host.native["workspace_id"],
                plan_digest=summary["manifest_digest"],
                routing=routing,
                checks=checks,
                visual=visual,
            ),
            "routing_id": routing["id"],
            "routing_digest": routing["digest"],
        }

        def before_dispatch():
            self.review_dispatch_guard(source, plan)

        def save_review(result, final):
            execution = result["execution"]
            self.check_coverage(
                {**binding, "payload": final, "execution": execution},
                routing,
                checks,
                visual,
            )
            return self.factory.save_artifact(
                role, final, key=self.key(role), execution=execution, source=source
            )

        batched = summary["requires_synthesis"]
        reports, receipts = [], []
        for batch in plan.batches:
            descriptor = batch.descriptor
            stage = {
                **common,
                "kind": "batch" if batched else "single",
                "number": descriptor["number"],
                "batch_digest": descriptor["digest"],
            }
            result = self.factory.run_role(
                role,
                key=f"{self.key(role)}:{stage['kind']}:{descriptor['number']}",
                payload={
                    **payload,
                    "candidate_diff": batch.diff,
                    "review_batch": {**descriptor, "paths": list(batch.paths)},
                },
                source=source,
                review_stage=stage,
                before_dispatch=before_dispatch,
            )
            if result is None:
                return None
            self.check_review_criteria(result["payload"], partial=batched)
            if not batched:
                return save_review(result, result["payload"])
            reports.append(result["payload"])
            receipts.append(result["receipt"])

        summaries = [
            {
                "batch": batch.descriptor["number"],
                "paths": list(batch.paths),
                "report": report,
            }
            for batch, report in zip(plan.batches, reports, strict=True)
        ]
        synthesis = self.factory.run_role(
            role,
            key=f"{self.key(role)}:synthesis",
            payload={
                **payload,
                "review_batches": summaries,
                "cross_batch_sections": synthesis_sections(plan, reports, source),
            },
            source=source,
            review_stage={
                **common,
                "kind": "synthesis",
                "batches_digest": digest(receipts),
            },
            before_dispatch=before_dispatch,
        )
        if synthesis is None:
            return None
        self.check_review_criteria(synthesis["payload"])
        final = {
            **combine_review_reports(reports, synthesis["payload"]),
            "review_coverage": {
                "schema_version": REVIEW_COVERAGE_VERSION,
                **common,
                "batches": receipts,
                "synthesis": synthesis["receipt"],
            },
        }
        return save_review(synthesis, final)

    def review(self):
        if coverage_enabled(self.host.snapshot) and self.wait_for_review_operation():
            return "running"
        checks = self.require_gate()
        routing = self.routing()
        source = self.source()
        plan = (
            current_review_plan(self.host, check_checkout=False)
            if coverage_enabled(self.host.snapshot)
            else None
        )
        difference = self.candidate_diff() if plan is None else None
        if plan is not None:
            routing_record = self.artifact("routing")
            try:
                require_review_operation_capacity(
                    list(self.host.native.get("intents", {}).values()),
                    routing_record["document"],
                    self.host.native["candidate"]["review_plan"],
                    routing["required_reviewers"],
                )
            except FactoryCoverageError as exc:
                raise FactoryReviewError(str(exc)) from None
        try:
            capture = self.capture_visual(routing, source)
            if capture is None:
                return "running"
            visual = self.saved_visual(routing, capture=capture, source=source)
        except ProjectWebProofUnavailable as exc:
            from .automatic import AutomaticChecksError

            raise AutomaticChecksError(str(exc), "waiting") from None
        except VisualEvidenceError as exc:
            raise FactoryReviewError(str(exc)) from None
        reviewed = []

        for role in routing["required_reviewers"]:
            saved = self.artifact(role)
            if saved is None:
                payload = self.review_payload(role, checks, routing, visual, capture)
                if plan is not None:
                    try:
                        saved = self.staged_reviewer(
                            role, payload, plan, source, visual
                        )
                    except FactoryContractError as exc:
                        raise FactoryReviewError(str(exc)) from None
                else:
                    saved = self.factory.run_role(
                        role,
                        key=self.key(role),
                        payload={**payload, "candidate_diff": difference},
                        source=source,
                    )
                if saved is None:
                    return "running"
            reviewed.append(
                (
                    role,
                    saved,
                    self.checked_review(saved, role, checks=checks, visual=visual),
                )
            )
        diagnostics = []
        blocked = False
        for role, _saved, payload in reviewed:
            blocked = blocked or payload["verdict"] == "blocked"
            for finding in payload["findings"]:
                diagnostics.append(
                    f"{role} {finding['id']}: {finding['summary']}\n"
                    + "\n".join(finding["evidence"])
                )
        if blocked:
            raise FactoryReviewError(
                "Required review blocked: " + "\n".join(diagnostics)[:16000]
            )
        if any(payload["verdict"] != "pass" for _role, _saved, payload in reviewed):
            return self.repair("reviews", "\n".join(diagnostics)[:16000])
        self.state["stage"] = "decision"
        self.host.save()
        return "continue"

    def check_coverage(self, document, routing, checks, visual):
        try:
            verify_review_coverage(
                document,
                workspace=self.host.native["candidate"],
                workspace_id=self.host.native["workspace_id"],
                routing=routing,
                checks=checks,
                visual=visual,
                evidence=local_review_evidence(self.host),
                coverage_required=True,
                criterion_ids=self.criterion_ids(),
            )
        except (FactoryCoverageError, FactoryContractError) as exc:
            raise FactoryReviewError(str(exc)) from None

    def checked_review(self, saved, role, *, checks=None, visual=None):
        payload = self.checked(saved, role)
        if coverage_enabled(self.host.snapshot):
            self.check_coverage(
                saved["document"], self.artifact("routing"), checks, visual
            )
        elif "review_coverage" in payload:
            raise FactoryReviewError(
                "Factory coverage requires a frozen candidate review plan."
            )
        self.check_review_criteria(payload)
        return payload

    def check_review_criteria(self, payload, *, partial=False):
        required = self.criterion_ids()
        coverage = payload["coverage"]
        if len(coverage) != len(set(coverage)) or not set(coverage) <= required:
            raise FactoryReviewError("Reviewer criterion coverage is invalid.")
        if any(
            not set(finding["criterion_ids"]) <= required
            for finding in payload["findings"]
        ):
            raise FactoryReviewError("Review finding references an unknown criterion.")
        if payload["verdict"] == "pass" and (
            not partial and set(coverage) != required or payload["findings"]
        ):
            raise FactoryReviewError(
                "Passing review must cover every criterion without unresolved findings."
            )
        if payload["verdict"] != "pass" and not payload["findings"]:
            raise FactoryReviewError(
                "A nonpassing review must explain a concrete finding."
            )

    def decision_inputs(self):
        checks = self.require_gate()
        routing = self.routing()
        build = self.artifact("build")
        if build is None:
            raise FactoryReviewError(
                "Decision requires the current imported builder artifact."
            )
        records = [checks, self.artifact("routing")]
        try:
            visual = self.saved_visual(routing)
        except VisualEvidenceError as exc:
            raise FactoryReviewError(str(exc)) from None
        if visual is not None:
            records.append(visual)
        for role in routing["required_reviewers"]:
            saved = self.artifact(role)
            if (
                saved is None
                or self.checked_review(saved, role, checks=checks, visual=visual)[
                    "verdict"
                ]
                != "pass"
            ):
                raise FactoryReviewError(
                    "Decision requires every current routed reviewer to pass."
                )
            records.append(saved)
        return build, records

    def checked_decision(self, saved, records):
        required = {record["id"] for record in records if record is not None}
        payload = self.checked(saved, "decision")
        if set(payload["artifact_ids"]) != required or len(
            payload["artifact_ids"]
        ) != len(required):
            raise FactoryReviewError(
                "Decision must reference the complete current gate and review set."
            )
        if payload["verdict"] != "ready":
            raise FactoryReviewError(
                "Factory decision is unresolved: " + payload["rationale"][:2000]
            )

    def require_saved_decision(self, base_sha):
        workspace = self.host.native["candidate"]["workspace"]
        if workspace["base_revision"] != base_sha:
            raise FactoryReviewError(
                "Private completion differs from the inspected base revision."
            )
        try:
            require_review_checkout(
                self.host.workspace().checkout,
                workspace["commit_sha"],
                workspace["tree_sha"],
                ancestor_sha=base_sha,
            )
        except ReviewBatchError as exc:
            raise FactoryReviewError(str(exc)) from None
        current_review_plan(self.host, check_checkout=False)
        _, records = self.decision_inputs()
        saved = self.artifact("decision")
        if saved is None or saved["id"] != self.state.get("current_decision"):
            raise FactoryReviewError(
                "Private completion requires the saved current factory decision."
            )
        self.checked_decision(saved, records)

    def publication_specification(self):
        from .delivery import DeliveryError
        from .factory_delivery import specification_criteria, verified_detail

        try:
            plan = verified_detail(self.host.native["plan"])
            saved = verified_detail(self.state["artifacts"].get("specification"))
            specification_criteria(plan, saved, self.host.native["context"]["id"])
        except DeliveryError as exc:
            raise FactoryReviewError(str(exc)) from None
        return saved["document"]["payload"]

    def decision(self):
        coverage = coverage_enabled(self.host.snapshot)
        if coverage and self.wait_for_review_operation(decision=True):
            return "running"
        build, records = self.decision_inputs()
        saved = self.artifact("decision")
        if saved is None:
            key = self.key("decision")
            request = self.state["roles"].get(key, {}).get("request")
            payload = {"build": build, "required_artifacts": records}
            if (request or {}).get("publication_decision") or (
                request is None
                and getattr(self.host, "run", {}).get("item", {}).get("source")
                == "github"
                and self.host.snapshot.get("fix_intent") != "private"
                and "followup" not in self.host.snapshot
            ):
                payload["publication_specification"] = deepcopy(
                    self.publication_specification()
                )

            def before_dispatch():
                current_review_plan(self.host)
                if self.decision_inputs() != (build, records) or (
                    "publication_specification" in payload
                    and self.publication_specification()
                    != payload["publication_specification"]
                ):
                    raise FactoryReviewError(
                        "Factory decision inputs changed before dispatch."
                    )

            saved = self.factory.run_role(
                "decision",
                key=key,
                payload=payload,
                source=self.source(),
                **({"before_dispatch": before_dispatch} if coverage else {}),
            )
            if saved is None:
                return "running"
        if coverage:
            current_review_plan(self.host)
        self.checked_decision(saved, records)
        self.state["current_decision"] = saved["id"]
        self.state["stage"] = "delivered-ready"
        self.host.native["phase"] = (
            "finish_private_fix"
            if self.host.snapshot.get("fix_intent") == "private"
            else "delivery"
        )
        self.host.save()
        return "continue"


class FactoryBrowserCapture:
    def __init__(self, host, factory_state):
        self.host = host
        self.state = factory_state

    def step(self, source):
        from viberr_executor.contracts import Profile, canonical

        capabilities = self.host.executor.capabilities()
        profiles = capabilities.get("profiles", [])
        registered = next(
            (item for item in profiles if item.get("profile_id") == "browser-ui"), None
        )
        if registered is None:
            raise FactoryReviewError("Required worker browser profile is unavailable.")
        try:
            profile = Profile.parse(
                {key: registered[key] for key in Profile.__dataclass_fields__}
            )
        except (KeyError, ValueError, TypeError):
            raise FactoryReviewError("Worker browser profile is malformed.") from None
        if (
            profile.phase != "validation"
            or profile.network_hosts
            or profile.backend_secret_env
        ):
            raise FactoryReviewError(
                "Browser checks require an offline, credential-free registered profile."
            )
        if registered.get("profile_digest") != profile.digest:
            raise FactoryReviewError("Worker browser profile changed.")
        allowed = {
            "cpu": self.host.policy.cpu_limit,
            "memory_mb": self.host.policy.memory_mb,
            "pids": self.host.policy.pids_limit,
            "workspace_mb": self.host.policy.workspace_mb,
        }
        if any(value > allowed[name] for name, value in asdict(profile.limits).items()):
            raise FactoryReviewError(
                "Registered browser limits exceed the frozen project policy."
            )
        binding = {
            "schema_version": 1,
            "revision": source.commit_sha,
            "tree_sha": source.tree_sha,
            "source_digest": source.digest,
            "application_image": profile.image,
            "browser_image": profile.image,
        }
        key = str(self.state["round"])
        captures = self.state.setdefault("browser", {})
        data = captures.get(key)
        if data is None:
            operation = str(uuid4())
            data = {"operation_id": operation, "binding": binding}
            captures[key] = data
            self.host.save()
        if data["binding"] != binding:
            raise FactoryReviewError(
                "Browser operation belongs to a different candidate."
            )
        operation = data["operation_id"]
        if "manifest" not in data:
            context = {"browser_binding": binding}
            self.host.executor.upload("source", source.archive)
            context_digest = self.host.executor.upload("context", canonical(context))[
                "sha256"
            ]
            data["manifest"] = {
                "schema_version": 1,
                "run_id": self.host.run_id,
                "operation_id": operation,
                "profile_id": profile.profile_id,
                "profile_digest": profile.digest,
                "source_digest": source.digest,
                "context_digest": context_digest,
                "phase": "validation",
                "limits": asdict(profile.limits),
                "deadline": self.host.stage_deadline("validation_timeout_seconds"),
                "network_hosts": [],
            }
            self.host.resources.reserve(self.host.run_id, operation)
            self.host.save()
        prepared = self.host.executor.prepare(data["manifest"])
        identity = validate_execution_identity(prepared.get("execution_identity"))
        if data.get("execution_identity") not in (None, identity):
            raise ReconciliationRequired("Browser operation worker identity changed.")
        data["execution_identity"] = identity
        self.host.save()
        self.host.resources.operation(
            self.host.run_id, data["manifest"], kind="validation"
        )
        observed = self.host.executor.status(operation)
        if observed.get("operation_id") != operation:
            raise FactoryReviewError("Browser status belongs to another operation.")
        if observed.get("state") == "unknown":
            raise ReconciliationRequired(
                "Browser operation is uncertain; retain its original identity."
            )
        if observed.get("execution_identity") != identity:
            raise ReconciliationRequired(
                "Browser status belongs to another worker instance or boot."
            )
        if observed.get("state") == "not-started":
            if not self.host.checkpoint(force_source=True):
                return None
            self.host.resources.dispatch(self.host.run_id, operation)
            self.host.executor.start(operation)
            return None
        if observed.get("state") == "running":
            self.host.status(
                "validation", detail="Rendering the current candidate for UX/UI review."
            )
            return None
        receipt = receipt_summary(observed)
        result = observed.get("result", {})
        if (
            result.get("exit_code") != 0
            or not observed.get("descendants_terminated")
            or any(
                result.get(name)
                for name in (
                    "canceled",
                    "timed_out",
                    "log_truncated",
                    "error",
                    "export_error",
                )
            )
        ):
            raise FactoryReviewError(
                "Required browser capture failed or did not stop cleanly."
            )
        if receipt.get("run_id") != self.host.run_id or any(
            receipt.get(name) != source.digest
            for name in ("source_digest", "export_digest")
        ):
            raise FactoryReviewError(
                "Browser capture changed its candidate source or run binding."
            )
        identity = receipt.get("execution_identity")
        if not isinstance(identity, dict) or identity != data["execution_identity"]:
            raise FactoryReviewError(
                "Browser capture lacks its actual worker identity."
            )
        worker_binding = {
            "run_id": self.host.run_id,
            "operation_id": operation,
            "execution_identity": identity,
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
        }
        report, archive = self.host.executor.browser_result(operation)
        from .browser_receipts import import_worker_capture

        root = Path(self.host.journal.directory) / "factory-browser" / self.host.run_id
        try:
            frames = import_worker_capture(
                report,
                archive,
                binding=binding,
                worker_binding=worker_binding,
                artifact_root=root,
            )
        except (ValueError, OSError) as exc:
            raise FactoryReviewError(
                "Browser capture does not match the current candidate: " + str(exc)
            ) from None
        data["receipts"] = frames
        data["archive_digest"] = hashlib.sha256(archive).hexdigest()
        self.host.save()
        return {
            "operation_id": operation,
            "archive_digest": data["archive_digest"],
            "receipts": frames,
            "receipt": receipt,
            "report_digest": digest(report),
            "source_binding": binding,
            "worker_binding": worker_binding,
        }
