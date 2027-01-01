"""Serve actual app routes against isolated trial data and controlled GitHub reads."""

from datetime import timedelta
from hashlib import sha256
from ipaddress import ip_address
import json
import os
import re
import sys
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse
from django.utils.crypto import constant_time_compare
from viberr_runner.factory_routing import REVIEWERS

RUNNER_TOKEN = "trial-rehearsal-runner"
OPERATOR_TOKEN = "trial-rehearsal-operator"
TRIAL_SCOPE = "99:1001,1002"
REPOSITORY = "example/project"
REPOSITORY_API = f"/repos/{REPOSITORY}"
REPOSITORY_URL = f"https://github.com/{REPOSITORY}"
REPOSITORY_ID = 99
OWNER_ID = 42
IMPORT_TOKEN = "trial-rehearsal-import"
READ_TOKEN = "trial-rehearsal-source"
WRITE_TOKEN = "trial-rehearsal-writer"
ISSUES = {
    1: (
        "Bootstrap paired frame readers",
        "Implement and package the tested frame reader from PLAN.md.",
    ),
    2: (
        "Implement the shared frame protocol",
        "Prerequisites #1. Build on the first reader and implement the versioned frame reader. "
        "Exercise the protocol against the checked-in TSV vectors.",
    ),
    17: (
        "Unrelated issue arriving during the trial",
        "Check a separate issue outside the selected scope.",
    ),
}
BACKLOG_PREREQUISITES = {
    3: "#2",
    4: "#2",
    5: "#2",
    6: "#4",
    7: "#5",
    8: "#6 and #7",
    9: "#3 and #8",
    10: "#9",
    11: "#9",
    12: "#10 and #11",
    13: "#10",
    14: "#12",
    15: "#13 and #14",
    16: "#15",
}
PUBLICATION_STATES = {
    "open": "awaiting_review",
    "closed": "closed_unmerged",
    "missing-ancestry": "blocked",
    "merged": "merged",
}


def issue_data(number, created):
    title, body = (
        ISSUES[number]
        if number in ISSUES
        else (
            f"Backlog issue {number}",
            f"Prerequisites {BACKLOG_PREREQUISITES[number]}. Leave this future work untouched.",
        )
    )
    return {
        "number": number,
        "id": 1000 + number,
        "title": title,
        "body": body,
        "state": "open",
        "user": {"id": OWNER_ID, "login": "fixture-owner"},
        "labels": [],
        "assignees": [],
        "created_at": created,
        "updated_at": created,
    }


def git_sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("A fixture Git commit is required.")
    return value


def completed_run_digest(run):
    rows = {
        "run": type(run).objects.values().get(pk=run.pk),
        "contexts": list(run.contexts.values()),
        "plans": list(run.plans.values()),
        "artifacts": list(run.factory_artifacts.values()),
        "evidence": list(run.evidence.values()),
    }
    return sha256(
        json.dumps(rows, cls=DjangoJSONEncoder, sort_keys=True).encode()
    ).hexdigest()


def factory_proof(run):
    roles = ("intake", "specification", "build", *REVIEWERS)
    results = {
        str(result_id): payload["receipt"]
        for result_id, payload in run.evidence.filter(kind="native_agent").values_list(
            "operation_id", "payload"
        )
    }
    proofs = {}
    for artifact in run.factory_artifacts.filter(role__in=roles):
        document = artifact.document
        coverage = document["payload"].get("review_coverage")
        result_ids = (
            [
                receipt["result_id"]
                for receipt in [*coverage["batches"], coverage["synthesis"]]
            ]
            if coverage is not None
            else [document["execution"]["result_id"]]
        )
        proofs[artifact.role] = {
            "artifact_id": str(artifact.pk),
            **{
                key: document[key]
                for key in (
                    "run_id",
                    "context_id",
                    "specification_id",
                    "base_sha",
                    "head_sha",
                    "tree_sha",
                    "source_digest",
                )
            },
            "execution_operation_id": document["execution"]["operation_id"],
            "receipts": [
                {
                    key: results[result_id][key]
                    for key in (
                        "operation_id",
                        "run_id",
                        "receipt_digest",
                        "source_digest",
                        "export_digest",
                    )
                }
                for result_id in result_ids
            ],
        }
        if artifact.role in REVIEWERS:
            proofs[artifact.role]["verdict"] = document["payload"]["verdict"]
    return proofs


class Trial:
    def __init__(self, application):
        self.application = application
        self.issues = {}
        self.base_sha = ""
        self.pull = {}
        self.original_base = ""
        self.merge_is_ancestor = False
        self.publication_base_is_ancestor = False
        self.captures_ready = False
        self.captures_complete = False
        self.stop_requested = False
        self.issue_list_revision = 0
        self.issue_list_deliveries = []
        self.imports = []
        self.publication_observations = []
        self.output_expiry_probe = None

    def github(self, url, token, etag="", **kwargs):
        from work_queue.github import GitHubAPIError

        path = urlsplit(url).path
        if token not in {IMPORT_TOKEN, READ_TOKEN}:
            raise GitHubAPIError("Unrecognized disposable import or source credential.")
        if path == f"{REPOSITORY_API}/issues":
            revision = f'"trial-{len(self.issues)}-{self.issue_list_revision}"'
            if etag == revision:
                return None, {"not_modified": "true"}
            issues = list(self.issues.values())
            self.issue_list_deliveries.append([issue["id"] for issue in issues])
            return issues, {"etag": revision}
        if path.startswith(f"{REPOSITORY_API}/issues/"):
            number, _, suffix = path.removeprefix(
                f"{REPOSITORY_API}/issues/"
            ).partition("/")
            if number.isdecimal() and int(number) in self.issues:
                return ([] if suffix == "comments" else self.issues[int(number)]), {}
        return self.provider_payload(path), {}

    def provider_payload(self, path):
        from viberr_runner.delivery import DeliveryError

        if path in {REPOSITORY_API, f"/repositories/{REPOSITORY_ID}"}:
            return {
                "id": REPOSITORY_ID,
                "owner": {"id": OWNER_ID},
                "full_name": REPOSITORY,
                "default_branch": "main",
                "html_url": REPOSITORY_URL,
                "archived": False,
                "disabled": False,
                "permissions": {"push": True},
            }
        if path == f"{REPOSITORY_API}/pulls":
            return [self.pull] if self.pull.get("state") == "open" else []
        if path == f"{REPOSITORY_API}/git/ref/heads/main":
            return {
                "ref": "refs/heads/main",
                "object": {"type": "commit", "sha": self.base_sha},
            }
        if path == f"{REPOSITORY_API}/branches/main":
            return {"name": "main", "commit": {"sha": self.base_sha}}
        if path == f"{REPOSITORY_API}/actions/runs":
            return {"total_count": 0, "workflow_runs": []}
        if self.pull:
            pull_path = f"{REPOSITORY_API}/pulls/{self.pull['number']}"
            if path == pull_path:
                return self.pull
            if path in {
                f"{pull_path}/reviews",
                f"{pull_path}/comments",
                f"{REPOSITORY_API}/issues/{self.pull['number']}/comments",
            }:
                return []
            compare_path = f"{REPOSITORY_API}/compare/"
            if path.startswith(compare_path):
                base, _, head = path.removeprefix(compare_path).partition("...")
                merge = self.pull.get("merge_commit_sha")
                if (base, head) == (self.original_base, merge):
                    contained = self.publication_base_is_ancestor
                elif (base, head) == (merge, self.base_sha):
                    contained = self.merge_is_ancestor
                else:
                    raise DeliveryError(
                        "Unexpected comparison in the disposable trial."
                    )
                status = (
                    ("identical" if base == head else "ahead")
                    if contained
                    else "diverged"
                )
                return {
                    "status": status,
                    "base_commit": {"sha": base},
                    "merge_base_commit": {"sha": base},
                }
        raise DeliveryError("Unexpected GitHub read in the disposable trial.")

    def provider_request(self, client, method, url, payload=None, **kwargs):
        from viberr_runner.delivery import DeliveryError

        if method != "GET" or client.token != WRITE_TOKEN:
            raise DeliveryError(
                "Only the selected disposable publication reader may observe the provider."
            )
        return self.provider_payload(urlsplit(url).path)

    def project(self):
        from projects.models import Project

        return Project.objects.get(repository_url=REPOSITORY_URL + ".git")

    def seed(self, data):
        from credentials.models import APISettings, Credential, RunnerPreflightGrant
        from django.db import transaction
        from django.utils import timezone
        from projects.models import Project, ValidationChecks
        from runner_control.auth import token_digest
        from runner_control.models import RunnerIdentity
        from runner_control.settings_models import RunnerSettings
        from runner_control.test_support import (
            set_test_token_budgets,
            verify_fixture_subscription,
        )
        from work_queue.models import QueueItem

        if self.issues:
            raise ValueError("The trial is already seeded.")
        self.original_base = self.base_sha = git_sha(data.get("base_sha"))

        def credential(name, provider, kind, value):
            result = Credential(name=name, provider=provider, kind=kind)
            result.set_secret(value)
            result.save()
            return result

        with transaction.atomic():
            runner = RunnerIdentity.objects.create(
                name="trial-rehearsal", token_digest=token_digest(RUNNER_TOKEN)
            )
            account = credential(
                "Trial fixes and review", "codex", "login", "managed-subscription-login"
            )
            verify_fixture_subscription(account)
            issue_credential = credential("Trial source", "github", "token", READ_TOKEN)
            import_credential = credential(
                "Trial issue import", "github", "token", IMPORT_TOKEN
            )
            writer = credential("Trial PR writer", "github", "token", WRITE_TOKEN)
            APISettings.objects.update_or_create(
                pk=1, defaults={"github_credential": import_credential}
            )
            for entry in (account, issue_credential, writer):
                RunnerPreflightGrant.objects.create(runner=runner, credential=entry)
            profile = RunnerSettings.objects.get(pk=1)
            profile.name = "Rehearsal"
            profile.identity = runner
            profile.enabled = True
            profile.implementation_backend = "codex"
            profile.implementation_model = "gpt-6.2-sol"
            profile.implementation_credential = account
            profile.review_mode = RunnerSettings.RouteMode.INHERIT
            profile.issue_credential = issue_credential
            profile.repository_credential = writer
            profile.save()
            set_test_token_budgets(profile, drains=[("weekly", 1440, 5)])
            now = timezone.now()
            Project.objects.create(
                name="Paired frame readers",
                repository_url=REPOSITORY_URL + ".git",
                monitored=True,
                fix_issues=True,
                require_independent_review=True,
                validation_profile=ValidationChecks.AUTOMATIC,
                base_branch="main",
                enabled_at=now,
                documentation_urls=["https://docs.example.net/watch/frame-format"],
            )
        created = (now - timedelta(days=30)).isoformat()
        self.issues = {number: issue_data(number, created) for number in range(1, 17)}
        expected_ids = list(range(1001, 1017))
        for expected in (16, 0):
            self.issue_list_revision += 1
            previous_deliveries = len(self.issue_list_deliveries)
            result = self.sync(expected)
            delivered = self.issue_list_deliveries[previous_deliveries:]
            rows = QueueItem.objects.filter(project=self.project())
            imported_ids = sorted(rows.values_list("github_issue_id", flat=True))
            if delivered != [expected_ids] or imported_ids != expected_ids:
                raise RuntimeError(
                    "Each discovery must deliver and retain the same 16 unique GitHub issue IDs."
                )
            self.imports.append(
                {
                    **result,
                    "unique_issues": len(imported_ids),
                    "delivered_issue_ids": delivered[0],
                }
            )

    def sync(self, created):
        from work_queue.tasks import import_auto_issues

        result = import_auto_issues()
        if result != {"projects": 1, "created": created, "failed": 0, "skipped": False}:
            raise RuntimeError(f"Unexpected disposable issue sync result: {result}")
        return result

    def enter_private(self):
        from django.db import transaction
        from projects.access import approved_recipients, runner_choices
        from projects.models import ProjectMode
        from runner_control.settings_models import RunnerSettings
        from work_queue.models import QueueItem
        from work_queue.services import change_issue_readiness

        project = self.project()
        if project.mode != ProjectMode.OBSERVE or project.backfill_issues:
            raise ValueError(
                "The backlog must be ignored before enabling trial backfill."
            )
        with transaction.atomic():
            for item in QueueItem.objects.filter(
                project=project, issue_number__range=(3, 16)
            ):
                if not change_issue_readiness(
                    item_id=item.pk,
                    project_id=project.pk,
                    version=item.assessment_version,
                    action="ignore",
                ):
                    raise RuntimeError(
                        "Could not ignore a backlog issue through the queue service."
                    )
            profile = RunnerSettings.objects.get(pk=1)
            project.mode = ProjectMode.PRIVATE
            project.runner_approvals = approved_recipients(
                runner_choices(project), [profile.pk]
            )
            project.backfill_issues = True
            project.save()

    def enter_contribute(self):
        from projects.models import ProjectMode
        from runner_control.models import Run
        from viberr_runner.private_fix import OUTCOME
        from work_queue.decisions import issue_readiness
        from work_queue.models import MergeEvidence, QueueItem

        project = self.project()
        bootstrap = QueueItem.objects.get(project=project, issue_number=1)
        dependent = QueueItem.objects.get(project=project, issue_number=2)
        if (
            project.mode != ProjectMode.PRIVATE
            or bootstrap.status != QueueItem.Status.SUCCEEDED
            or issue_readiness(dependent)[0] != "waiting"
            or MergeEvidence.objects.filter(repository_id=REPOSITORY_ID).exists()
            or not bootstrap.runs.filter(
                state=Run.State.COMPLETED,
                native_outcome=OUTCOME,
                result_url="",
            ).exists()
        ):
            raise ValueError(
                "A private success must retain its history and leave #2 waiting."
            )
        project.mode = ProjectMode.CONTRIBUTE
        project.publish_prs = True
        project.save()

    def observe(self, step, data):
        from runner_control.models import Run
        from runner_control.publication_observations import observe_run
        from work_queue.decisions import issue_readiness
        from work_queue.models import MergeEvidence, QueueItem

        run = Run.objects.get(
            item__project=self.project(),
            item__issue_number=1,
            native_outcome="delivered",
        )
        pull = data.get("pull")
        expected = PUBLICATION_STATES[step]
        if (
            not isinstance(pull, dict)
            or type(data.get("head_is_ancestor")) is not bool
            or type(data.get("publication_base_is_ancestor")) is not bool
        ):
            raise ValueError("Controlled PR state and local Git ancestry are required.")
        if (pull.get("state"), pull.get("merged"), data["head_is_ancestor"]) != {
            "open": ("open", False, False),
            "closed": ("closed", False, False),
            "missing-ancestry": ("closed", True, False),
            "merged": ("closed", True, True),
        }[step]:
            raise ValueError(
                "Controlled PR evidence does not match the requested phase."
            )
        self.pull = pull
        self.base_sha = git_sha(data.get("base_sha"))
        self.merge_is_ancestor = data["head_is_ancestor"]
        self.publication_base_is_ancestor = data["publication_base_is_ancestor"]
        if self.publication_base_is_ancestor != pull["merged"]:
            raise ValueError(
                "The local merge commit must include the original publication base."
            )
        self.sync(0)
        cursor = run.native_status.get("publication_observation", {})
        # Rehearse provider transitions without waiting out the real observer's polling interval.
        if cursor.pop("next_attempt_at", None):
            Run.objects.filter(pk=run.pk).update(
                native_status={**run.native_status, "publication_observation": cursor}
            )
        observe_run(run.pk)
        run.refresh_from_db()
        status = run.native_status.get("publication_observation", {}).get("status")
        following = QueueItem.objects.get(project=self.project(), issue_number=2)
        readiness = issue_readiness(following)[0]
        merges = MergeEvidence.objects.filter(
            repository_id=REPOSITORY_ID, issue_number=1
        )
        if (
            status != expected
            or readiness != ("ready" if step == "merged" else "waiting")
            or merges.count() != int(step == "merged")
        ):
            raise RuntimeError(
                f"Unexpected publication observation at {step}: {status}, issue #2 {readiness}."
            )
        self.publication_observations.append(
            {
                "phase": step,
                "status": status,
                "issue_2_readiness": readiness,
                "base_sha": self.base_sha,
                "merge_sha": pull.get("merge_commit_sha") or "",
                "merge_is_ancestor": self.merge_is_ancestor,
                "publication_base_is_ancestor": self.publication_base_is_ancestor,
            }
        )
        self.captures_ready |= step == "open"

    def proof(self):
        from runner_control.models import RetainedFix, Run, RunBuildOutput
        from work_queue.decisions import current_assessment, issue_readiness
        from work_queue.models import MergeEvidence, QueueItem

        project = self.project()
        issues = {}
        for item in (
            QueueItem.objects.filter(project=project)
            .select_related("project")
            .order_by("issue_number")
        ):
            readiness, reason = issue_readiness(item)
            issues[str(item.issue_number)] = {
                "item_id": item.pk,
                "issue_id": item.github_issue_id,
                "readiness": readiness,
                "reason": reason,
                "status": item.status,
                "prerequisites": (current_assessment(item) or {}).get(
                    "prerequisites", []
                ),
                "explicit_dependencies": item.dependencies,
                "assessment_version": item.assessment_version,
            }
        runs = []
        for run in (
            Run.objects.filter(item__project=project)
            .select_related("item", "retention")
            .order_by("created_at")
        ):
            runs.append(
                {
                    "id": str(run.pk),
                    "number": run.item.issue_number,
                    "workflow": run.configuration_snapshot.get("workflow"),
                    "state": run.state,
                    "outcome": run.native_outcome,
                    "result_url": run.result_url,
                    "retention_acknowledged": bool(
                        getattr(
                            getattr(run, "retention", None),
                            "reporting_acknowledged_at",
                            None,
                        )
                    ),
                    "evidence": list(run.evidence.values_list("kind", flat=True)),
                    "artifacts": list(
                        run.factory_artifacts.values_list("role", flat=True)
                    ),
                    "retained_fix": run.configuration_snapshot.get("retained_fix"),
                    "private_run_sha256": (
                        completed_run_digest(run)
                        if run.native_outcome == "fixed_privately"
                        else None
                    ),
                    "factory_proof": (
                        factory_proof(run)
                        if run.native_outcome in {"fixed_privately", "delivered"}
                        else {}
                    ),
                }
            )
        retained_fixes = RetainedFix.objects.filter(
            original__item__project=project
        ).values("original_id", "request_id", "replay_id", "bundle_digest")
        build_outputs = (
            RunBuildOutput.objects.filter(run__item__project=project)
            .order_by("run_id", "path")
            .values(
                "id",
                "run_id",
                "validation__operation_id",
                "operation_id",
                "path",
                "tested_commit",
                "size",
                "sha256",
                "expires_at",
            )
        )
        return {
            "schema_version": 1,
            "project_id": project.pk,
            "mode": project.mode,
            "backfill_issues": project.backfill_issues,
            "approved_build_outputs": project.build_outputs,
            "build_outputs": list(build_outputs),
            "issues": issues,
            "runs": runs,
            "imports": self.imports,
            "publication_observations": self.publication_observations,
            "merge_evidence": list(
                MergeEvidence.objects.filter(repository_id=REPOSITORY_ID).values(
                    "issue_number", "pull_number", "merge_sha", "provenance"
                )
            ),
            "retained_fixes": list(retained_fixes),
        }

    def control(self, action, data):
        from django.utils import timezone

        if action == "wait-captures":
            return {"ready": self.captures_ready, "captured": self.captures_complete}
        if action == "captures-complete" and self.captures_ready:
            self.captures_complete = True
            return {"captured": True}
        if action == "stop":
            self.stop_requested = True
            return {"stopped": True}
        if action == "probe-build-output-expiry":
            from runner_control.models import RunBuildOutput

            output = (
                RunBuildOutput.objects.filter(
                    run__item__project=self.project(),
                    run__item__issue_number=2,
                    run__native_outcome="delivered",
                )
                .only("run_id", "expires_at")
                .get(pk=data["output_id"])
            )
            self.output_expiry_probe = (
                f"/api/v1/operator/runs/{output.run_id}/build-outputs/{output.pk}/",
                output.expires_at,
            )
            return {"expires_at": output.expires_at}
        if action == "seed":
            self.seed(data)
        elif action == "private":
            self.enter_private()
        elif action == "contribute":
            self.enter_contribute()
        elif action == "arrive" and 17 not in self.issues:
            self.issues[17] = issue_data(17, timezone.now().isoformat())
            self.sync(1)
        elif action in PUBLICATION_STATES:
            self.observe(action, data)
        elif action != "proof":
            raise ValueError("Unknown trial step or duplicate issue arrival.")
        return self.proof()

    def __call__(self, environ, start_response):
        path = environ["PATH_INFO"]
        if self.output_expiry_probe is not None and path == self.output_expiry_probe[0]:
            _, expires_at = self.output_expiry_probe
            self.output_expiry_probe = None
            # Advance only the download's clock so the saved output and History captures remain intact.
            with patch(
                "runner_control.build_outputs.timezone",
                SimpleNamespace(now=lambda: expires_at),
            ):
                return self.application(environ, start_response)
        if not path.startswith("/rehearsal/"):
            return self.application(environ, start_response)
        if not constant_time_compare(
            environ.get("HTTP_AUTHORIZATION", ""), f"Bearer {RUNNER_TOKEN}"
        ):
            response = JsonResponse(
                {"error": "Disposable rehearsal authentication required."}, status=403
            )
        elif environ["REQUEST_METHOD"] != "POST":
            response = JsonResponse(
                {"error": "Use POST for a rehearsal step."}, status=405
            )
        else:
            try:
                size = int(environ.get("CONTENT_LENGTH") or 0)
                if not 0 <= size <= 32768:
                    raise ValueError("Rehearsal control body is too large.")
                data = json.loads(environ["wsgi.input"].read(size)) if size else {}
                if not isinstance(data, dict):
                    raise ValueError("Rehearsal control body must be an object.")
                response = JsonResponse(
                    self.control(path.removeprefix("/rehearsal/").rstrip("/"), data)
                )
            except ValueError as exc:
                response = JsonResponse({"error": str(exc)}, status=400)
        start_response(
            f"{response.status_code} {response.reason_phrase}", list(response.items())
        )
        return response


class TrialRequestHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass


class TrialServer(WSGIServer):
    def get_request(self):
        request, address = super().get_request()
        request.settimeout(10)
        return request, address


def main():
    if (
        os.environ.get("VIBERR_DISPOSABLE_ACCEPTANCE") != "1"
        or os.environ.get("VIBERR_TRIAL_SCOPE") != TRIAL_SCOPE
        or os.environ.get("VIBERR_POSTGRES_DB") != "viberr_checks"
        or os.environ.get("VIBERR_POSTGRES_USER") != "viberr_checks"
        or os.environ.get("VIBERR_POSTGRES_HOST") != "postgres"
    ):
        raise RuntimeError(
            "The trial app requires the disposable rehearsal database and exact scope."
        )
    address = ip_address(sys.argv[1])
    if (
        address.version != 4
        or not address.is_private
        or address.is_loopback
        or address.is_unspecified
    ):
        raise RuntimeError(
            "The trial app must bind to its private runner network address."
        )

    from django.db import connection
    from viberr_app.wsgi import application

    # The ordinary web process and its schedulers remain connected to viberr_checks.
    connection.settings_dict["TEST"]["NAME"] = f"rehearsal_{uuid4().hex}"
    connection.creation.create_test_db(verbosity=0, autoclobber=False)
    trial = Trial(application)
    try:
        with (
            patch.object(settings, "VIBERR_API_TOKEN", OPERATOR_TOKEN),
            patch("work_queue.github.github_read", side_effect=trial.github),
            patch(
                "runner_control.analysis_source.github_read", side_effect=trial.github
            ),
            patch("runner_control.review_source.github_read", side_effect=trial.github),
            patch(
                "viberr_runner.delivery.GitHubDeliveryClient.request",
                autospec=True,
                side_effect=trial.provider_request,
            ),
            patch(
                "socket.create_connection",
                side_effect=RuntimeError(
                    "External HTTP is disabled in the disposable app."
                ),
            ),
            make_server(
                str(address),
                8796,
                trial,
                server_class=TrialServer,
                handler_class=TrialRequestHandler,
            ) as server,
        ):
            server.timeout = 1
            print("Disposable rehearsal app ready.", flush=True)
            deadline = monotonic() + 1800
            while not trial.stop_requested and monotonic() < deadline:
                server.handle_request()
    finally:
        connection.creation.destroy_test_db("viberr_checks", verbosity=0)


if __name__ == "__main__":
    main()
