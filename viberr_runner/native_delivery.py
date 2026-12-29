"""One journaled publication, reconciled before any repeated mutation."""

from contextlib import contextmanager
from dataclasses import replace
import time
from uuid import uuid4

from .backends import BackendInterrupted
from .client import APIError, AuthenticationError, NotFoundError
from .delivery import (
    DeliveryError,
    DeliveryReadUnavailable,
    DeliveryRejected,
    DeliveryUnknown,
    SupervisorGit,
)
from .merge_github import MergeGitHub, exact_pull
from .native_contract import validate_fork
from .native_github import fork_url
from .native_sessions import NativeSession
from .native_workspace import verify_candidate_history
from .processes import current_execution
from .publication_description import describe_pull, verified_validation
from .recovery import (
    ReconciliationRequired,
    check_native_acknowledgement,
    documentation_claim,
    verify_claim_identity,
)
from .workspaces import WorkspaceError, git
from .factory_delivery import (
    PublicationBaseChanged,
    factory_delivery_barrier,
    factory_enabled,
    require_human_delivery,
)


class NativeDelivery:
    def __init__(self, lifecycle):
        if getattr(lifecycle, "snapshot", {}).get("fix_intent") == "private":
            raise DeliveryError("Private fixes cannot enter the publication lifecycle.")
        self.host = lifecycle
        self.native = lifecycle.native
        self.data = self.native.setdefault("delivery", {})

    @property
    def followup(self):
        snapshot = getattr(self.host, "snapshot", {})
        if "followup" not in snapshot:
            return None
        from .followup import validate_followup

        return validate_followup(snapshot["followup"])

    def repository_grant(self, *, reconciliation=False):
        grant = self.host.secret("repository", reconciliation=reconciliation)
        if not reconciliation:
            configuration = self.host.snapshot
            credential = grant["credential"]
            reference = configuration["effective"].get("repository_credential_id")
            if credential["id"] != reference or not any(
                entry["id"] == reference
                and entry["secret_version"] == credential["version"]
                for entry in configuration.get("credential_references", ())
            ):
                raise DeliveryError(
                    "Selected repository credential changed before publication."
                )
        return grant

    def clients(self, *, reconciliation=False):
        token = self.repository_grant(reconciliation=reconciliation)["material"][
            "secret"
        ]
        transport_read = self.host.read
        if (
            reconciliation
            and self.data.get("push_dispatched")
            and self.followup is not None
        ):
            transport_read = self.dispatched_followup_read
        return MergeGitHub(
            token, read_only=reconciliation, read=transport_read
        ), SupervisorGit(token=token, read_only=reconciliation, read=transport_read)

    def dispatched_followup_read(self, key, operation):
        from .native_reads import read

        return read(self.host, "dispatched-followup:" + key, operation, cooldown=60)

    def identity(self, github, *, for_write=False, check_base=False):
        workspace = self.native["candidate"]["workspace"]
        context = self.native["context"]["document"]["repository"]
        fork = context.get("fork")
        selected = self.host.snapshot.get("fork")
        if (
            (fork is None) != (selected is None)
            or ("fork" in context and fork is None)
            or ("fork" in workspace) != (fork is not None)
            or workspace.get("fork") != fork
            or self.data.get("workspace", workspace) != workspace
        ):
            raise ReconciliationRequired(
                "Publication fork differs from its frozen checkout."
            )
        if fork is not None:
            validate_fork(
                selected,
                upstream_id=workspace["repository_id"],
                upstream_repository=workspace["repository"],
                unresolved=True,
            )
            if (
                selected["repository"].casefold() != fork["repository"].casefold()
                or selected["repository_id"] not in (None, fork["repository_id"])
                or selected["owner_id"] not in (None, fork["owner_id"])
            ):
                raise ReconciliationRequired(
                    "Publication fork differs from the original selection."
                )
        checkout = self.host.workspace()
        if (checkout.branch_name, checkout.resolved_base_branch) != (
            workspace["branch"],
            workspace["base_branch"],
        ):
            raise ReconciliationRequired(
                "Publication refs differ from the original checkout."
            )
        identity, _ = github.repository(
            repository_id=workspace["repository_id"],
            require_push=for_write and fork is None,
            require_available=for_write and fork is not None,
        )
        current = self.native["repository"]
        frozen = self.native.get("repository_at_checkout", context)
        if (
            identity["repository_id"] != workspace["repository_id"]
            or identity["repository"] != workspace["repository"]
            or identity["repository_url"] != current["repository_url"]
            or identity["owner_id"] != current.get("owner_id")
            or identity["owner_id"] != frozen.get("owner_id", current.get("owner_id"))
        ):
            if self.followup is not None and not self.data.get("push_dispatched"):
                raise DeliveryError(
                    "The owned pull request repository or owner changed before publication."
                )
            raise ReconciliationRequired(
                "Repository namespace or owner changed; reconcile the original publication."
            )
        expected_default = frozen.get("default_branch", frozen.get("base_branch"))
        if (for_write or check_base) and identity["default_branch"] != expected_default:
            raise DeliveryError(
                "Repository default branch changed; retry with a fresh task context."
            )
        if for_write or check_base:
            if workspace["branch"] == identity["default_branch"]:
                raise DeliveryError(
                    "The task branch matches the GitHub upstream default branch."
                )
            current_base = github.base_sha(workspace)
            if current_base != workspace["base_revision"]:
                raise PublicationBaseChanged(workspace, current_base)
        remote_url = identity["repository_url"]
        if fork is not None:
            verified = github.fork(
                fork,
                identity,
                require_push=for_write,
                branch=workspace["branch"] if for_write or check_base else None,
            )
            remote_url = fork_url(verified)
        return workspace, replace(checkout, repository_url=remote_url)

    def verify(self):
        from viberr_executor.artifacts import snapshot
        from viberr_executor.contracts import Rejected

        from .native_validation import CandidateSource

        workspace = self.host.workspace()
        candidate = self.native["candidate"]
        head = git(["rev-parse", "HEAD"], workspace.checkout)
        if head != candidate["workspace"]["commit_sha"]:
            raise DeliveryError(
                "Publication checkout differs from the validated commit."
            )
        exact = CandidateSource.from_git(workspace.checkout, head)
        if exact.digest != candidate["source_digest"] or exact.tree_sha != candidate[
            "workspace"
        ].get("tree_sha"):
            raise DeliveryError("Publication tree differs from independent validation.")
        result = verified_validation(self.host, exact)
        try:
            clean = (
                snapshot(workspace.checkout) == exact.archive
                and git(["write-tree"], workspace.checkout) == exact.tree_sha
            )
        except (OSError, Rejected, WorkspaceError):
            clean = False
        if not clean:
            raise DeliveryError("Publication checkout contains uncommitted changes.")
        followup = self.followup
        start = candidate["workspace"]["base_revision"]
        if followup is not None:
            prior = followup["workspace"]
            if any(
                candidate["workspace"].get(key) != value
                for key, value in prior.items()
                if key not in {"commit_sha", "tree_sha"}
            ) or candidate["workspace"].get("fork") != prior.get("fork"):
                raise DeliveryError(
                    "Repair publication differs from its owned pull request refs."
                )
            start = prior["commit_sha"]
            if (
                exact.tree_sha == prior["tree_sha"]
                or git(["rev-list", "--parents", "-n", "1", head], workspace.checkout)
                != f"{head} {start}"
            ):
                raise DeliveryError(
                    "Repair publication requires one changed commit on the validated pull request head."
                )
        if "retained_fix" in getattr(self.host, "snapshot", {}):
            from .retained_candidate import require_restored_candidate

            retained = self.host.retained_candidate
            if start != retained.base_sha:
                raise DeliveryError(
                    "Publication base differs from the retained candidate."
                )
            require_restored_candidate(workspace, retained, source=exact)
        else:
            verify_candidate_history(workspace, start, head)
        decision = factory_delivery_barrier(self.host)
        return result, (decision or {}).get("pending_verification")

    def register(self, stage, workspace):
        from .native_contract import delivery_intent

        if self.followup is not None and stage != "push":
            raise DeliveryError(
                "A pull request repair may publish only its validated branch update."
            )
        if "publication_id" not in self.data:
            self.data["publication_id"] = str(uuid4())
        self.data.setdefault("workspace", workspace)
        if self.data["workspace"] != workspace:
            raise ReconciliationRequired(
                "Publication namespace changed after its immutable intent."
            )
        if self.followup is None:
            self.data["marker_required"] = True
        self.host.save()
        payload = delivery_intent(
            **self.host.context_binding(),
            publication_id=self.data["publication_id"],
            stage=stage,
            workspace_id=self.native["workspace_id"],
            workspace=workspace,
        )
        identity = self.host.intent(
            payload, f"publication:{self.data['publication_id']}:{stage}"
        )
        self.data.setdefault("intents", {})[stage] = identity
        self.host.save()
        return identity

    def restore_publication_metadata(self):
        request = self.host.state.get("request") or {}
        received = (
            request.get("payload", {}).get("operation_id")
            if request.get("status") == "received"
            else None
        )
        changed = False
        for key, record in self.native.get("metadata", {}).items():
            payload = record["payload"]
            kind = record["kind"]
            delivery_intent = kind == "native_intent" and payload["kind"] == "delivery"
            if kind != "native_delivery" and not delivery_intent:
                continue
            identity = record["operation_id"]
            if not record.get("acknowledged") and identity == received:
                self.host.artifact(kind, payload, key)
            if not delivery_intent or not record.get("acknowledged"):
                continue
            owned = self.native.setdefault("intents", {})
            if identity not in owned:
                owned[identity] = payload
                changed = True
            information = payload["data"]
            if information["workspace_id"] != self.native["workspace_id"]:
                continue
            stage = information["stage"]
            if self.followup is not None and stage != "push":
                raise ReconciliationRequired(
                    "The repair journal contains an unrelated publication stage."
                )
            intents = self.data.setdefault("intents", {})
            if (
                information["publication_id"] != self.data.get("publication_id")
                or information["workspace"]
                != self.data.get("workspace", information["workspace"])
                or intents.get(stage, identity) != identity
                or owned[identity] != payload
            ):
                raise ReconciliationRequired(
                    "Acknowledged publication intent differs from its journal binding."
                )
            if stage not in intents:
                intents[stage] = identity
                self.data.setdefault("workspace", information["workspace"])
                changed = True
        if changed:
            self.host.save()

    def fact(self, workspace, *, pull=None):
        from .native_contract import delivery_record

        suffix = "pr" if pull else "push"
        if self.native.get("publication_history"):
            suffix = workspace["commit_sha"] + ":" + suffix
        key = "publication-fact:" + suffix
        intent_ids = [self.data["intents"]["push"]]
        if pull and self.followup is None:
            intent_ids.append(self.data["intents"]["create_pr"])
        previous = self.native.get("metadata", {}).get(key)
        if previous and set(previous["payload"]["intent_ids"]) == set(intent_ids):
            intent_ids = previous["payload"]["intent_ids"]
        payload = delivery_record(
            intent_ids=intent_ids,
            workspace_id=self.native["workspace_id"],
            publication_id=self.data["publication_id"],
            workspace=workspace,
            pushed_sha=workspace["commit_sha"],
            pull_request=pull,
        )
        self.host.artifact("native_delivery", payload, key)

    def step(self):
        try:
            return self._step()
        except PublicationBaseChanged as observation:
            if "retained_fix" in getattr(self.host, "snapshot", {}):
                raise DeliveryError(
                    "Publication base changed since the retained candidate was verified."
                ) from None
            if self.followup is not None:
                raise DeliveryError(
                    "The owned pull request base changed before repair publication."
                ) from None
            if not factory_enabled(getattr(self.host, "snapshot", {})):
                raise
            from .factory_recovery import FactoryRecovery

            return FactoryRecovery(self.host, self.native["factory"]).base_changed(
                observation
            )

    def _step(self):
        require_human_delivery(self.host.policy)
        if self.data.get(
            "checkpoint"
        ) == "reporting_pending" or "termination" in self.native.get("metadata", {}):
            self.host.terminate()
            return self.report()
        if not self.data.get("checkpoint"):
            return self.push()
        workspace = self.data["workspace"]
        pull = self.data.get("pull_request")
        if pull is None:
            pull = self.pull(workspace)
            if pull is None:
                return "wait"
            self.data["pull_request"] = pull
            self.host.save()
        self.fact(workspace, pull=pull)
        if self.data["checkpoint"] == "pushed":
            self.data["checkpoint"] = "pr_verified"
            self.host.save()
            return "continue"
        evidence = self.evidence(workspace, pull)
        self.host.artifact("verified_delivery", evidence, "verified-delivery")
        self.host.terminate()
        self.data["checkpoint"] = "reporting_pending"
        self.host.save()
        return "continue"

    @property
    def create_pending(self):
        return bool(self.data.get("create_dispatched")) and not self.data.get(
            "create_rejected"
        )

    @property
    def reconciliation_pending(self):
        return self.create_pending or (
            bool(self.data.get("push_dispatched"))
            and (
                self.followup is not None
                or (
                    "retained_fix" in getattr(self.host, "snapshot", {})
                    and not self.data.get("checkpoint")
                )
            )
        )

    def push(self):
        followup = self.followup
        if self.data.get("push_dispatched"):
            workspace = self.observe_push()
        else:
            if not self.data.get("intents") and not self.host.checkpoint(
                force_source=True
            ):
                return "wait"
            self.verify()
            github, transport = self.clients(reconciliation=True)
            workspace, checkout = self.identity(
                github, check_base=not self.data.get("intents")
            )
            commit = workspace["commit_sha"]
            remote = transport.observed_remote(checkout)
            if followup is not None and remote != followup["workspace"]["commit_sha"]:
                raise DeliveryError(
                    "The owned pull request branch no longer has its validated head."
                )
            if remote == commit:
                raise ReconciliationRequired(
                    "An unowned pre-existing task ref cannot be adopted by this run."
                )
            if followup is None and remote and remote != self.data.get("previous_head"):
                raise ReconciliationRequired(
                    "Owned task branch contains an unexpected remote commit."
                )
            self.source_issue_number(workspace)
            self.host.status(
                "delivery", detail="Publishing the independently validated commit."
            )
            intent = self.register("push", workspace)
            if not self.host.checkpoint(publication_intent=intent):
                return "wait"
            github, transport = self.clients()
            _, checkout = self.identity(github, for_write=True)
            if (
                remote
                and git(["merge-base", remote, commit], checkout.checkout) != remote
            ):
                raise DeliveryError(
                    "Publication must fast-forward the previously owned task branch."
                )
            if transport.observed_remote(checkout) != remote:
                if followup is not None:
                    raise DeliveryError(
                        "The owned pull request branch changed during push authorization."
                    )
                raise ReconciliationRequired(
                    "Task branch changed during push authorization."
                )
            if not self.host.publication_dispatch_checkpoint():
                return "wait"
            if "fork" in workspace:
                github, _ = self.clients()
                _, checkout = self.identity(github, for_write=True)
            _, transport = self.clients()

            def mark_dispatched():
                if followup is not None:
                    self.host.verify_followup()
                    if not self.host.publication_dispatch_checkpoint():
                        raise BackendInterrupted(
                            "Pull request repair publication paused before dispatch."
                        )
                self.repository_grant()
                if not self.host.local_checkpoint():
                    raise BackendInterrupted("Git publication paused before dispatch.")
                self.data["push_dispatched"] = True
                self.host.save()

            try:
                transport.push_once(
                    checkout, commit, expected_head=remote, on_launch=mark_dispatched
                )
            except DeliveryError:
                if not self.data.get("push_dispatched"):
                    if followup is not None:
                        raise
                    raise DeliveryError(
                        "Git push could not start; inspect the selected repository transport."
                    ) from None
                # Even a nonzero Git exit can follow a completed remote receive.
                raise ReconciliationRequired(
                    "Push outcome requires read-only reconciliation of the same ref."
                ) from None
            if "fork" in workspace or followup is not None:
                try:
                    self.observe_push()
                except DeliveryError:
                    raise ReconciliationRequired(
                        "Push requires verified reconciliation of its original repository and ref."
                    ) from None
            elif transport.observed_remote(checkout) != commit:
                raise ReconciliationRequired(
                    "Pushed branch is not visible; retain the same publication."
                )
        self.data["pushed_sha"] = workspace["commit_sha"]
        self.host.save()
        self.fact(workspace)
        self.data["checkpoint"] = "pushed"
        self.host.save()
        return "continue"

    @contextmanager
    def reconciliation_execution(self):
        def checkpoint():
            return not self.host.host.stop.is_set()

        token = current_execution.set((time.monotonic() + 60, checkpoint, checkpoint))
        try:
            yield
        finally:
            current_execution.reset(token)

    def observe_push(self):
        with self.reconciliation_execution():
            github, transport = self.clients(reconciliation=True)
            workspace, checkout = self.identity(github)
            if transport.observed_remote(checkout) != workspace["commit_sha"]:
                raise ReconciliationRequired(
                    "The dispatched push is not visible at the owned commit; retain publication ownership."
                )
        return workspace

    def find_pull(self, github, workspace):
        markers = None
        if self.create_pending:
            publication_marker = self.publication_marker()
            markers = (
                (
                    publication_marker,
                    publication_marker.replace(
                        "viberr-publication:", "vibearr-publication:"
                    ),
                )
                if self.data.get("marker_required")
                else (f"Run: `{self.host.run_id}`",)
            )
        pull = github.find_native(
            workspace["repository"],
            workspace["branch"],
            workspace["base_branch"],
            workspace["commit_sha"],
            workspace["repository_id"],
            markers=markers,
            **self.pull_binding(workspace),
        )
        if pull is not None and not (
            self.create_pending and "create_pr" in self.data["intents"]
        ):
            raise ReconciliationRequired(
                "An unowned pre-existing PR cannot be adopted by this run."
            )
        return pull

    def pull_binding(self, workspace):
        if "fork" not in workspace:
            return {}
        return {
            "fork": workspace["fork"],
            "upstream_owner_id": self.native["repository"]["owner_id"],
        }

    def observe_pull(self, workspace):
        followup = self.followup
        with self.reconciliation_execution():
            try:
                github, _ = self.clients(reconciliation=True)
                verified, _ = self.identity(github)
                if verified != workspace:
                    raise ReconciliationRequired(
                        "PR lookup differs from its frozen publication workspace."
                    )
                if followup is None:
                    return self.find_pull(github, workspace)
                return self.observe_updated_pull(github, workspace, followup)
            except DeliveryError:
                if followup is None:
                    raise
                raise ReconciliationRequired(
                    "The repaired head is not verified on the original pull request; retain publication ownership."
                ) from None

    def observe_updated_pull(self, github, workspace, followup):
        from .native_reads import NativeReadExhausted

        number = followup["pull_number"]
        owner = followup["owner_id"]
        raw = github.pull(workspace["repository"], number)
        try:
            return exact_pull(raw, workspace, number, upstream_owner_id=owner)
        except DeliveryError:
            exact_pull(raw, followup["workspace"], number, upstream_owner_id=owner)

        def await_updated_head():
            raise DeliveryReadUnavailable(
                "The original pull request still shows its previous head."
            )

        # Poll the exact PR even after exhausting fast retries so a later read can resolve it.
        try:
            return self.host.read(
                "followup-head:" + workspace["commit_sha"], await_updated_head
            )
        except NativeReadExhausted:
            raise DeliveryError(
                "The original pull request still shows its previous head."
            ) from None

    def pull(self, workspace):
        pull = self.observe_pull(workspace)
        if pull is not None or self.followup is not None:
            return pull
        if self.data.get("create_dispatched"):
            raise ReconciliationRequired(
                "Retain the original PR publication and reconcile its outcome before retrying."
            )
        title, body = self.pull_contents(workspace, *self.verify())
        intent = self.register("create_pr", workspace)
        if not self.host.checkpoint(publication_intent=intent):
            return None
        github, transport = self.clients()
        _, checkout = self.identity(github, for_write=True)
        self.require_tested_ref(transport, checkout, workspace["commit_sha"])
        if not self.host.publication_dispatch_checkpoint():
            return None
        if "fork" in workspace:
            github, transport = self.clients()
            _, checkout = self.identity(github, for_write=True)
            self.require_tested_ref(transport, checkout, workspace["commit_sha"])
        github, _ = self.clients()
        if not self.host.local_checkpoint():
            return None
        self.data["create_dispatched"] = True
        self.host.save()
        try:
            return github.create_native(
                workspace["repository_id"],
                workspace["repository"],
                workspace["branch"],
                workspace["base_branch"],
                workspace["commit_sha"],
                title,
                body,
                **self.pull_binding(workspace),
            )
        except DeliveryUnknown:
            raise ReconciliationRequired(
                "PR creation outcome requires lookup of the same branch and commit."
            ) from None
        except DeliveryRejected:
            self.data["create_rejected"] = True
            self.host.save()
            raise

    @staticmethod
    def require_tested_ref(transport, checkout, commit):
        if transport.observed_remote(checkout) != commit:
            raise DeliveryError(
                "Task branch no longer points to the independently validated commit."
            )

    def _confirmed_record(self, record, kind):
        if record["kind"] != kind:
            raise ReconciliationRequired(
                "Saved completion has a different artifact kind."
            )
        if record.get("acknowledged") is True:
            return True
        operation = record["operation_id"]
        prefix = f"/api/v1/runner/runs/{self.host.run_id}/"
        try:
            response = self.host.client.request(
                "GET", f"{prefix}operations/{operation}/"
            ).get("response")
        except NotFoundError:
            return False
        except AuthenticationError:
            raise
        except APIError:
            raise ReconciliationRequired(
                "Publication completion acknowledgement is unavailable."
            ) from None
        pending = check_native_acknowledgement(
            self.host.state, self.host.run_id, self.host.token, record, response
        )
        if pending is not None:
            pending.update(status="received", response=response)
        record["acknowledged"] = True
        self.host.save()
        return True

    def _confirmed_delivery(self):
        metadata = self.native.get("metadata", {})
        verified = metadata.get("verified-delivery")
        termination = metadata.get("termination")
        if not verified or not termination:
            return False
        if not self._confirmed_record(
            verified, "verified_delivery"
        ) or not self._confirmed_record(termination, "native_termination"):
            return False
        evidence = verified["payload"]
        pull = self.data.get("pull_request")
        if (
            not pull
            or evidence["run_id"] != self.host.run_id
            or evidence["configuration_revision"]
            != self.host.run["run"]["configuration_revision"]
            or evidence["operation_id"] != verified["operation_id"]
            or evidence["delivery"]["pull_request"] != pull
            or not any(
                entry["intent_id"] == self.data.get("intents", {}).get("create_pr")
                and entry["stage"] == "create_pr"
                and entry["state"] == "known_pr"
                and entry["publication_id"] == self.data.get("publication_id")
                and entry["pull_request"] == pull
                and entry["pushed_sha"] == evidence["delivery"]["pushed_sha"]
                for entry in termination["payload"]["publications"]
            )
        ):
            raise ReconciliationRequired(
                "Saved termination differs from the verified pull request."
            )
        return True

    def report_confirmed_delivery(self):
        if self._confirmed_delivery():
            return self.report(already_verified=True)
        return None

    def _completion_state(self, *, already_verified):
        try:
            return self.host.client.reconcile(self.host.run_id)["run"]
        except AuthenticationError:
            raise
        except APIError:
            if already_verified:
                raise ReconciliationRequired(
                    "Verified publication completion is unavailable."
                ) from None
            raise

    def _withheld_completion(self, remote, *, already_verified):
        if "documentation_catalog_withheld" not in remote:
            return False
        self.host.run["run"] = verify_claim_identity(self.host.run["run"], remote)
        self.host.save()
        if not documentation_claim(self.host.run):
            raise ReconciliationRequired(
                "Withheld documentation is outside the owned issue scope."
            )
        if remote["state"] == "active" and not (
            already_verified or self._confirmed_delivery()
        ):
            raise ReconciliationRequired(
                "Withheld documentation prevents confirming this publication."
            )
        return True

    def report(self, *, already_verified=False):
        require_human_delivery(self.host.policy)
        pull = self.data["pull_request"]
        remote = self._completion_state(already_verified=already_verified)
        withheld = self._withheld_completion(remote, already_verified=already_verified)
        if remote["state"] == "active" and not (already_verified or withheld):
            try:
                factory_delivery_barrier(self.host)
            except AuthenticationError:
                raise
            except (DeliveryError, APIError):
                if (
                    not documentation_claim(self.host.run)
                    or not self._confirmed_delivery()
                ):
                    raise
                current = self._completion_state(already_verified=True)
                if not self._withheld_completion(current, already_verified=True):
                    verify_claim_identity(self.host.run["run"], current)
                    if current["state"] != "completed":
                        raise
                remote = current
            else:
                self.host.status(
                    "delivery",
                    detail=pull["url"],
                    validation_status="passed",
                    force=True,
                )
        if remote["state"] == "completed":
            if (
                remote["result_status"] != "succeeded"
                or remote["result_url"] != pull["url"]
                or remote.get("native_outcome") != "delivered"
            ):
                raise ReconciliationRequired(
                    "Recorded completion conflicts with the original native delivery."
                )
            return "reporting_pending"
        if remote["state"] != "active":
            raise ReconciliationRequired(
                "Native publication no longer owns its completion record."
            )
        self.host.client.request(
            "POST",
            f"/api/v1/runner/runs/{self.host.run_id}/finish/",
            {
                "claim_token": self.host.token,
                "status": "succeeded",
                "result_url": pull["url"],
                "error_summary": "",
                "outcome": "delivered",
            },
        )
        return "reporting_pending"

    def source_issue_number(self, workspace):
        item = self.host.run["item"]
        if item.get("source") != "github":
            return None
        source = self.native["context"]["document"]["source"]
        number = source.get("issue_number")
        if (
            type(number) is not int
            or not 0 < number <= 2**63 - 1
            or number != item.get("issue_number")
            or source.get("repository_id") != workspace["repository_id"]
            or item.get("github_repository_id") != workspace["repository_id"]
        ):
            raise DeliveryError(
                "Publication requires the owned numeric GitHub issue identity."
            )
        return number

    def publication_marker(self):
        return f"<!-- viberr-publication:{self.data['publication_id']} -->"

    def pull_contents(self, workspace, result, decision_pending=None):
        return describe_pull(
            self.host,
            workspace,
            result,
            self.source_issue_number(workspace),
            self.publication_marker(),
            decision_pending,
        )

    def evidence(self, workspace, pull):
        session = NativeSession.from_data(self.native["agent"]["session"])
        if "evidence_id" not in self.data:
            self.data["evidence_id"] = str(uuid4())
            self.host.save()
        return {
            "schema_version": 2,
            "execution_kind": "native",
            "run_id": self.host.run_id,
            "operation_id": self.data["evidence_id"],
            "runner_id": self.host.state["runner_id"],
            "configuration_revision": self.host.run["run"]["configuration_revision"],
            "policy_digest": self.host.policy.digest,
            "context": {
                "id": self.native["context"]["id"],
                "digest": self.native["context"]["digest"],
            },
            "runtime": {
                "image_digest": session.image_digest,
                "profile_id": session.manifest["profile_id"],
                "agent_version": self.native["agent"]["agent_version"],
                "session_id": self.native["agent"]["session_id"],
            },
            "workspace": workspace,
            "validation": self.native["validation"]["evidence"],
            "delivery": {
                "mode": self.host.policy.delivery_mode,
                "pull_request": pull,
                "pushed_sha": workspace["commit_sha"],
            },
        }

    def recorded_facts(self):
        facts = {}
        for record in self.native.get("metadata", {}).values():
            if record["kind"] != "native_delivery" or not record.get("acknowledged"):
                continue
            payload = record["payload"]
            for identity in payload["intent_ids"]:
                intent = self.native["intents"].get(identity, {})
                if intent.get("kind") != "delivery":
                    continue
                if not payload["pull_request"] and facts.get(identity, {}).get(
                    "pull_request"
                ):
                    continue
                facts[identity] = {
                    "intent_id": identity,
                    "publication_id": payload["publication_id"],
                    "stage": intent["data"]["stage"],
                    "state": "known_pr" if payload["pull_request"] else "known_push",
                    "pushed_sha": payload["pushed_sha"],
                    "pull_request": payload["pull_request"],
                }
        return facts

    def reconcile_publications(self):
        facts = self.recorded_facts()
        intents = self.data.get("intents", {})
        if self.data.get("push_dispatched") and intents.get("push") not in facts:
            self.fact(self.observe_push())
        if self.data.get("push_dispatched") and self.followup is not None:
            push = self.recorded_facts()[intents["push"]]
            if push["pull_request"] is None:
                workspace = self.data["workspace"]
                pull = self.observe_pull(workspace)
                self.data["pull_request"] = pull
                self.host.save()
                self.fact(workspace, pull=pull)
        if self.create_pending and intents.get("create_pr") not in facts:
            workspace = self.data["workspace"]
            pull = self.data.get("pull_request")
            if pull is None:
                pull = self.observe_pull(workspace)
                if pull is None:
                    raise ReconciliationRequired(
                        "PR creation outcome is unknown; cancellation retains its claim and slot."
                    )
                self.data["pull_request"] = pull
                self.host.save()
            self.fact(workspace, pull=pull)
        facts = self.recorded_facts()
        for stage, intent_id in intents.items():
            facts.setdefault(
                intent_id,
                {
                    "intent_id": intent_id,
                    "publication_id": self.data["publication_id"],
                    "stage": stage,
                    "state": "not_started",
                    "pushed_sha": "",
                    "pull_request": None,
                },
            )
        return list(facts.values())
