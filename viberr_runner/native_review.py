"""Run one qualified read-only reviewer against the claim's pinned source."""

import hashlib
import time
from uuid import uuid4

from .client import APIError, AmbiguousRequest, ConflictError, UnavailableError
from .delivery import DeliveryReadUnavailable
from .native_contract import agent_intent, agent_result, digest, identifier
from .native_conformance import FactoryNativeAdapter, require_private_review
from .native_lifecycle import NativeFailure
from .native_reads import NativeReadExhausted, NativeReadWait
from .native_sessions import NativeSession
from .native_workspace import artifact_file, save_artifact
from .recovery import ReconciliationRequired
from .review_contract import (
    PULL_FIELDS,
    REVIEW_PROMPT,
    review_lines,
    review_source,
    validate_review_report,
)
from .workspaces import Workspace, private_directory

ROLE = "reviewer-code"


class ReviewLifecycle:
    workflow = "review"
    label = "Private review"
    active_detail = "Reviewing the pinned pull request."
    source_mode = "bundle"
    prompt = REVIEW_PROMPT
    outcome = "reviewed"
    intent_key = "review-intent"
    validate_report = staticmethod(validate_review_report)

    def __init__(self, host):
        self.host = host
        self.data = host.native.setdefault(self.workflow, {})
        self.run_id = identifier(host.run_id)
        self.executor = host.executor
        self.resources = host.resources
        self.effective = host.snapshot["effective"]

    def recover_intent(self):
        self.restore_intent(self.intent_key)

    def restore_intent(self, key):
        record = self.host.native.get("metadata", {}).get(key)
        if not record or record["operation_id"] in self.host.native.get("intents", {}):
            return
        request = self.host.state.get("request") or {}
        if (
            record["acknowledged"]
            or request.get("payload", {}).get("operation_id") == record["operation_id"]
        ):
            self.host.intent(record["payload"], key)

    def step(self):
        if not self.host.local_checkpoint():
            if self.host.host.stop.is_set():
                return "wait"
            raise NativeFailure(f"{self.label} deadline expired.")
        if self.data.get("finish"):
            return self.finish()

        supervising = self.data.get("start_intent") is True
        deadline = self.host.stage_deadline("implementation_timeout_seconds")
        if not supervising:
            self.host.check_model_deadline(deadline)
        verify = None
        if supervising and time.time() - self.data.get("source_checked_at", 0) >= 30:
            verify = self.verify_authority
        if not self.checkpoint("periodic" if supervising else "stage", verify):
            return "wait"

        adapter = self.adapter()
        if not self.data.get("operation_id"):
            self.data["operation_id"] = str(uuid4())
            self.host.save()
        if not callable(getattr(self.executor, "termination_receipt", None)):
            raise NativeFailure(
                f"{self.label} requires protected executor presence receipts."
            )

        workspace = self.workspace()
        with workspace.locked():
            source = self.source_archive(workspace, adapter.profile)
            session = self.session(adapter, source, deadline)
            intent_id = self.host.intent(
                agent_intent(
                    context_id=self.run_id,
                    context_digest=self.data["source_digest"],
                    policy_digest=self.host.policy.digest,
                    attempt=0,
                    session=session,
                    workspace_id=None,
                ),
                self.intent_key,
            )
            observed = adapter.reconcile(session)
            if observed["state"] == "not-started":
                return self.start(adapter, session, deadline)
            if observed["state"] == "running":
                if observed.get("paused") is True:
                    if verify is None and not self.checkpoint(
                        "periodic", self.verify_authority
                    ):
                        return "wait"
                    if not self.resume():
                        return "wait"
                self.host.status("review", detail=self.active_detail)
                return "wait"
            if (
                observed["state"] != "exited"
                or observed.get("descendants_terminated") is not True
            ):
                raise ReconciliationRequired(
                    f"{self.label} outcome or termination is unconfirmed."
                )
            if not self.report_checkpoint():
                return "wait"
            self.collect_report(adapter, session, source, observed, intent_id)
        return self.finish()

    def workspace(self):
        directory = private_directory(self.host.host.workspaces.directory / self.run_id)
        return Workspace(self.run_id, "", "", "", "", "", directory)

    def report_checkpoint(self):
        return True

    def adapter(self):
        adapter = FactoryNativeAdapter(
            self.host.registry.create(
                self.effective["implementation_backend"], self.executor
            ),
            ROLE,
            self.executor.capabilities(),
        )
        require_private_review(
            adapter.profile,
            analysis=self.workflow == "analysis",
            triage=self.workflow == "triage",
        )
        if self.data.get("role_profile", adapter.profile) != adapter.profile:
            raise NativeFailure(
                f"Qualified {self.workflow} worker changed during this claim."
            )
        return adapter

    def source_request(self, mode, **fields):
        payload = {"claim_token": self.host.token, "mode": mode, **fields}

        def request():
            try:
                return self.host.client.request(
                    "POST",
                    f"/api/v1/runner/runs/{self.run_id}/{self.workflow}/source/",
                    payload,
                )
            except (AmbiguousRequest, UnavailableError):
                raise DeliveryReadUnavailable(
                    f"{self.label} source is temporarily unavailable."
                ) from None
            except APIError as exc:
                if type(exc) is not APIError and not isinstance(exc, ConflictError):
                    raise
                raise NativeFailure(
                    f"Current {self.workflow} authority rejected the pinned source. Sync and retry the current revision."
                ) from None

        try:
            response = self.host.read(f"{self.workflow}-source:{mode}", request)
        except NativeReadWait:
            self.pause()
            raise
        except NativeReadExhausted:
            raise NativeFailure(
                f"GitHub {self.workflow} source is unavailable after three attempts. Sync and retry the current revision."
            ) from None
        if (
            self.workflow in {"analysis", "triage"}
            and response.get("eligible") is False
            and response.get("code") == f"{self.workflow}_paused"
        ):
            self.pause()
            raise NativeReadWait("Waiting for native execution to resume.")
        if response.get("eligible") is not True:
            if (
                self.workflow == "triage"
                and response.get("code") == "triage_source_superseded"
            ):
                self.pause()
                raise NativeReadWait("Waiting for a fresh issue source observation.")
            reason = response.get("reason")
            if not isinstance(reason, str) or not 0 < len(reason) <= 500:
                reason = (
                    f"The pinned source could not be verified for {self.label.lower()}."
                )
            raise NativeFailure(reason)
        return response

    def source_archive(self, workspace, profile):
        operation = self.data["operation_id"]
        if "source_digest" not in self.data:
            response = self.source_request(self.source_mode, role_profile=profile)
            try:
                bundle = response["bundle"]
                source, lines = self.pack_source(bundle)
                source_digest = hashlib.sha256(source).hexdigest()
                if source_digest != response["source_digest"]:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise NativeFailure(
                    f"{self.label} source differs from the pinned identity or digest."
                ) from None
            save_artifact(workspace, operation, "input.tar", source)
            self.data.update(
                source_digest=source_digest, role_profile=profile, lines=lines
            )
            self.host.save()
        else:
            source = artifact_file(workspace, operation, "input.tar").read_bytes()
            if hashlib.sha256(source).hexdigest() != self.data["source_digest"]:
                raise NativeFailure(f"The saved {self.label.lower()} source changed.")
        return source

    def pack_source(self, bundle):
        pinned = {key: self.host.snapshot["review"][key] for key in PULL_FIELDS}
        if bundle["pull"] != pinned:
            raise ValueError
        return review_source(bundle), review_lines(bundle)

    def session(self, adapter, source, deadline):
        operation = self.data["operation_id"]
        if "session" in self.data and not self.resources.path(self.run_id).exists():
            raise ReconciliationRequired(f"{self.label} resource inventory is missing.")
        self.resources.bind(self.run_id, self.executor)
        if "session" not in self.data:
            account = self.data.get("account")
            grant = (
                self.host.implementation_grant(account)
                if account
                else self.host.secret("implementation")
            )
            reference = grant["credential"]
            account = {
                "backend": self.effective["implementation_backend"],
                "credential_id": self.effective["implementation_credential_id"],
                "credential_version": reference["version"],
                "model": self.effective["implementation_model"],
            }
            if (
                reference["id"] != account["credential_id"]
                or reference["provider"] != account["backend"]
            ):
                raise NativeFailure(
                    f"{self.label} implementation grant differs from the pinned account."
                )
            self.data["account"] = account
            self.host.save()
            self.resources.reserve(self.run_id, operation)
            session = adapter.prepare(
                run_id=self.run_id,
                operation_id=operation,
                source=source,
                prompt=self.prompt,
                model=account["model"],
                policy=self.host.policy.to_data(),
                deadline=deadline,
                credential=grant,
            )
            self.resources.operation(self.run_id, session.manifest, kind="agent")
            self.data["session"] = session.to_data()
            self.host.save()
        session = NativeSession.from_data(self.data["session"])
        account = self.data["account"]
        context = adapter.adapter.context(
            account, self.prompt, session.auth_kind, factory_role=ROLE
        )
        expected = {
            "run_id": self.run_id,
            "operation_id": operation,
            "source_digest": self.data["source_digest"],
            "context_digest": digest(context),
            "deadline": deadline,
        }
        if session.account != account or any(
            session.manifest[key] != value for key, value in expected.items()
        ):
            raise ReconciliationRequired(
                f"{self.label} session differs from the immutable request."
            )
        self.resources.verify_presence(
            self.resources.load(self.run_id), operation, self.executor
        )
        return session

    def verify_authority(self):
        self.source_request("check")
        self.adapter()
        self.host.implementation_grant(self.data["account"])
        self.data["source_checked_at"] = time.time()
        self.host.save()

    def pause(self):
        if self.data.get("start_intent") and not self.data.get("finish"):
            self.resources.controls(self.run_id, self.executor, pause=True)

    def resume(self):
        def before_resume():
            return (
                self.host.local_checkpoint()
                and self.host.host.checkpoint(checkpoint="periodic", resume=True)
                and self.host.local_checkpoint()
            )

        resumed = self.resources.controls(
            self.run_id, self.executor, pause=False, before_resume=before_resume
        )
        if resumed is None:
            self.host.report_control_wait()
            return False
        return True

    def checkpoint(self, checkpoint, verify=None):
        if self.host.host.checkpoint(checkpoint=checkpoint, verify_authority=verify):
            return True
        self.pause()
        self.host.report_control_wait()
        return False

    def start(self, adapter, session, deadline):
        def before_start():
            self.host.check_model_deadline(deadline)
            if not self.checkpoint("model", self.verify_authority):
                return False
            self.host.check_model_deadline(deadline)
            if not self.host.local_checkpoint():
                return False
            self.data["start_intent"] = True
            self.host.save()
            self.resources.dispatch(self.run_id, self.data["operation_id"])
            return True

        if adapter.start(session, before_start=before_start) is not None:
            self.host.status("review", detail=self.active_detail, force=True)
        return "wait"

    def collect_report(self, adapter, session, source, observed, intent_id):
        outcome = adapter.outcome(session, source)
        try:
            report = self.validate_report(outcome["role_result"], self.data["lines"])
        except ValueError:
            raise NativeFailure(
                "The reviewer returned an invalid or unsafe report. Retry the current revision."
            ) from None
        proof = agent_result(
            intent_id=intent_id,
            session=session,
            outcome=outcome,
            observed=observed,
            report_digest=digest(report),
        )
        receipt = proof["receipt"]
        if (
            receipt["source_digest"] != self.data["source_digest"]
            or receipt["export_digest"] != self.data["source_digest"]
        ):
            raise NativeFailure(f"{self.label} outcome changed the read-only source.")
        self.host.artifact("native_agent", proof, f"{self.workflow}-agent")
        self.save_finish(report)

    def save_finish(self, report):
        self.host.terminate()
        self.prepare_finish(report)

    def prepare_finish(self, report):
        self.data["finish"] = {
            "claim_token": self.host.token,
            "status": "succeeded",
            "outcome": self.outcome,
            "result_url": "",
            "error_summary": "",
            f"{self.workflow}_report": report,
        }
        self.host.save()

    def finish(self):
        if (
            not self.checkpoint("periodic", self.verify_authority)
            or not self.host.local_checkpoint()
        ):
            return "wait"
        try:
            self.host.client.request(
                "POST",
                f"/api/v1/runner/runs/{self.run_id}/finish/",
                self.data["finish"],
            )
        except APIError as exc:
            if type(exc) is not APIError and not isinstance(exc, ConflictError):
                raise
            raise NativeFailure(
                f"Current {self.workflow} authority rejected the report. Sync and retry the current revision."
            ) from None
        return "reporting_pending"
