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
INTENT_KEY = "review-intent"


class ReviewLifecycle:
    def __init__(self, host):
        self.host = host
        self.data = host.native.setdefault("review", {})
        self.run_id = identifier(host.run_id)
        self.executor = host.executor
        self.resources = host.resources
        self.effective = host.snapshot["effective"]

    def recover_intent(self):
        record = self.host.native.get("metadata", {}).get(INTENT_KEY)
        if not record or record["operation_id"] in self.host.native.get("intents", {}):
            return
        request = self.host.state.get("request") or {}
        if (
            record["acknowledged"]
            or request.get("payload", {}).get("operation_id") == record["operation_id"]
        ):
            self.host.intent(record["payload"], INTENT_KEY)

    def step(self):
        if not self.host.local_checkpoint():
            if self.host.host.stop.is_set():
                return "wait"
            raise NativeFailure("Private review deadline expired.")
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
                "Private review requires protected executor presence receipts."
            )

        directory = private_directory(self.host.host.workspaces.directory / self.run_id)
        workspace = Workspace(self.run_id, "", "", "", "", "", directory)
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
                INTENT_KEY,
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
                self.host.status("review", detail="Reviewing the pinned pull request.")
                return "wait"
            if (
                observed["state"] != "exited"
                or observed.get("descendants_terminated") is not True
            ):
                raise ReconciliationRequired(
                    "Private review outcome or termination is unconfirmed."
                )
            self.collect_report(adapter, session, source, observed, intent_id)
        return self.finish()

    def adapter(self):
        adapter = FactoryNativeAdapter(
            self.host.registry.create(
                self.effective["implementation_backend"], self.executor
            ),
            ROLE,
            self.executor.capabilities(),
        )
        require_private_review(adapter.profile)
        if self.data.get("role_profile", adapter.profile) != adapter.profile:
            raise NativeFailure("Qualified review worker changed during this claim.")
        return adapter

    def source_request(self, mode, *, role_profile=None):
        payload = {"claim_token": self.host.token, "mode": mode}
        if role_profile is not None:
            payload["role_profile"] = role_profile

        def request():
            try:
                return self.host.client.request(
                    "POST", f"/api/v1/runner/runs/{self.run_id}/review/source/", payload
                )
            except (AmbiguousRequest, UnavailableError):
                raise DeliveryReadUnavailable(
                    "Review source is temporarily unavailable."
                ) from None
            except APIError as exc:
                if type(exc) is not APIError and not isinstance(exc, ConflictError):
                    raise
                raise NativeFailure(
                    "Current review authority rejected the pinned pull request. Sync and retry the current revision."
                ) from None

        try:
            response = self.host.read("review-source:" + mode, request)
        except NativeReadWait:
            self.pause()
            raise
        except NativeReadExhausted:
            raise NativeFailure(
                "GitHub review source is unavailable after three attempts. Sync and retry the current revision."
            ) from None
        if response.get("eligible") is not True:
            reason = response.get("reason")
            if not isinstance(reason, str) or not 0 < len(reason) <= 500:
                reason = (
                    "The pinned pull request could not be verified for private review."
                )
            raise NativeFailure(reason)
        return response

    def source_archive(self, workspace, profile):
        operation = self.data["operation_id"]
        if "source_digest" not in self.data:
            response = self.source_request("bundle", role_profile=profile)
            try:
                bundle = response["bundle"]
                pinned = {key: self.host.snapshot["review"][key] for key in PULL_FIELDS}
                if bundle["pull"] != pinned:
                    raise ValueError
                source = review_source(bundle)
                lines = review_lines(bundle)
                source_digest = hashlib.sha256(source).hexdigest()
                if source_digest != response["source_digest"]:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise NativeFailure(
                    "Review source differs from the pinned pull request or digest."
                ) from None
            save_artifact(workspace, operation, "input.tar", source)
            self.data.update(
                source_digest=source_digest, role_profile=profile, lines=lines
            )
            self.host.save()
        else:
            source = artifact_file(workspace, operation, "input.tar").read_bytes()
            if hashlib.sha256(source).hexdigest() != self.data["source_digest"]:
                raise NativeFailure("The saved private review source changed.")
        return source

    def session(self, adapter, source, deadline):
        operation = self.data["operation_id"]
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
                    "Private review implementation grant differs from the pinned account."
                )
            self.data["account"] = account
            self.host.save()
            self.resources.reserve(self.run_id, operation)
            session = adapter.prepare(
                run_id=self.run_id,
                operation_id=operation,
                source=source,
                prompt=REVIEW_PROMPT,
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
            account, REVIEW_PROMPT, session.auth_kind, factory_role=ROLE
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
                "Private review session differs from the immutable request."
            )
        self.resources.verify_presence(
            self.resources.load(self.run_id), operation, self.executor
        )
        return session

    def verify_authority(self):
        self.adapter()
        self.host.implementation_grant(self.data["account"])
        self.source_request("check")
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
            self.host.status(
                "review", detail="Reviewing the pinned pull request.", force=True
            )
        return "wait"

    def collect_report(self, adapter, session, source, observed, intent_id):
        outcome = adapter.outcome(session, source)
        try:
            report = validate_review_report(outcome["role_result"], self.data["lines"])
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
            raise NativeFailure("Private review outcome changed the read-only source.")
        self.host.artifact("native_agent", proof, "review-agent")
        self.host.terminate()
        self.data["finish"] = {
            "claim_token": self.host.token,
            "status": "succeeded",
            "outcome": "reviewed",
            "result_url": "",
            "error_summary": "",
            "review_report": report,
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
                "Current review authority rejected the report. Sync and retry the current revision."
            ) from None
        return "reporting_pending"
