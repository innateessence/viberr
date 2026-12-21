"""Authorize browser login changes against the saved connection and runner."""

from datetime import timedelta
import os
from pathlib import Path
from uuid import uuid4

from django.db import transaction
from django.db.models import F, Q
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from runner_control.auth import token_digest
from runner_control.models import Run, RunnerIdentity
from runner_control.recovery_services import record_cancellation_request
from runner_control.services import lock_controller
from vibearr_executor.control_token import read_control_token
from vibearr_runner.compact_connections import MediationClient
from vibearr_runner.login_protocol import (
    CALLBACK,
    FINGERPRINT,
    LIFETIME,
    PREFIX,
    authorization_key,
    challenge,
)

from .connection_presentation import present_connection_labels
from .connection_scopes import issue_grant, permits
from .models import Credential, SubscriptionLogin
from .references import snapshot_credential_ids


TOKEN_FILE = Path("/run/vibearr/runner/api-token")
START_ACTIONS = {"start", "inspect", "disconnect", "recover", "cleanup"}
FLOW_ACTIONS = {"status", "cancel", "submit"}
IN_PROGRESS = {"starting", "challenge", "authorizing", "retry", "cleanup_pending"}
MESSAGES = {
    "connected": "Subscription login saved.",
    "disconnected": "Subscription disconnected.",
    "disconnected_pending": "Subscription disconnected. Runner cleanup is pending.",
    "verified": "The runner has a stored subscription login. Model readiness and usage are checked separately.",
    "missing": "The runner has no usable login for this connection.",
    "failed": "Provider sign-in failed or was denied.",
    "expired": "This sign-in expired or the runner restarted.",
    "cancelled": "Sign-in cancelled.",
    "wrong_account": "Sign in to the same account. Save a new connection to use another account.",
    "unverified_account": "The saved login has no verified account identity. Use a new connection to replace it.",
    "active": "Wait for active work to finish before changing a subscription login.",
    "in_use": "Another sign-in owns this runner. Finish it or wait for it to expire.",
    "offline": "The configured runner is unavailable. Check Health and try again.",
    "retry": "The runner has not confirmed the outcome. Check this sign-in again.",
    "cleanup_pending": "The runner is stopping sign-in. Check again for confirmation.",
    "invalid_code": "Enter the full one-time code shown by Claude, including the part after #.",
    "needs_recovery": "Sign in from Docker, then verify the new login here.",
}


@sensitive_variables()
def runner_channel(*, lock=False):
    try:
        if (TOKEN_FILE.parent / "restore-required.json").exists():
            return None, None
        token = read_control_token(TOKEN_FILE)
    except (OSError, ValueError):
        return None, None
    queryset = (
        RunnerIdentity.objects.select_for_update() if lock else RunnerIdentity.objects
    )
    runner = queryset.filter(
        enabled=True,
        name=os.environ.get("VIBEARR_RUNNER_NAME", "docker-runner"),
        token_digest=token_digest(token),
    ).first()
    if runner is None or not FINGERPRINT.fullmatch(runner.controller_digest):
        return None, None
    return runner, MediationClient(
        "http://runner:8792",
        authorization_key(token, runner.pk, runner.controller_digest),
        timeout=3,
    )


def runner_proof(runner):
    return salted_hmac(
        "credentials.browser-login.runner.v1",
        f"{runner.pk}:{runner.token_digest}:{runner.controller_digest}",
        algorithm="sha256",
    ).hexdigest()


def session_proof(request):
    scope = request.session.get("connection_scope", "")
    return (
        salted_hmac(
            "credentials.browser-login.session.v1", scope, algorithm="sha256"
        ).hexdigest()
        if scope
        else ""
    )


def identity(credential):
    return {"provider": credential.provider, "credential_id": credential.pk}


def target(credential, runner, login=None):
    return [
        runner_proof(runner),
        str(login.attempt) if login else credential.updated_at.isoformat(),
    ]


def flow_grants(request, credential, runner, login):
    return {
        action: issue_grant(
            request.session,
            credential,
            f"subscription-{action}",
            target(credential, runner, login),
        )
        for action in FLOW_ACTIONS
    }


def current_attempt(request, credential, runner, login):
    return (
        login
        and login.attempt
        and login.runner_id == runner.pk
        and login.session == session_proof(request)
        and login.version == credential.secret_version
        and login.runner_proof == runner_proof(runner)
    )


def login_context(request, credential):
    if credential.kind != Credential.Kind.LOGIN or credential.revoked_at:
        return {}
    runner, _ = runner_channel()
    login = SubscriptionLogin.objects.filter(credential_id=credential.pk).first()
    context = {
        "subscription": True,
        "login_saved": bool(
            runner and login and login.available and not login.disconnected_at
        ),
        "login_disconnected": bool(login and login.disconnected_at),
        "login_pending": bool(login and login.cleanup_pending),
    }
    if runner is None:
        return context
    context.update(
        login_actions={
            action: issue_grant(
                request.session,
                credential,
                f"subscription-{action}",
                target(credential, runner),
            )
            for action in START_ACTIONS
        },
    )
    if (
        current_attempt(request, credential, runner, login)
        and login.expires_at > timezone.now()
    ):
        context["login_resume"] = flow_grants(request, credential, runner, login)[
            "status"
        ]
    return context


def clear_attempt(login):
    login.attempt = None
    login.cancel_requested = False
    login.expires_at = None
    login.session = ""


def scope(credential, login):
    return {
        **identity(credential),
        "operation": str(login.attempt),
        "session": login.session,
        "runner": login.runner_id,
        "version": login.version,
        "expires_at": login.expires_at.timestamp(),
        "account": login.account,
    }


def connection_changed(credential):
    Credential.objects.filter(pk=credential.pk).update(updated_at=timezone.now())


@sensitive_variables()
def inspect(channel, credential, login, *, recover):
    try:
        result = channel.request(PREFIX + "inspect", identity(credential))
    except ValueError:
        SubscriptionLogin.objects.filter(credential_id=credential.pk).update(
            available=False
        )
        return "offline"
    account = result.get("account", "")
    if result.get("state") != "connected":
        SubscriptionLogin.objects.filter(credential_id=credential.pk).update(
            available=False
        )
        return "missing"
    if not isinstance(account, str) or not FINGERPRINT.fullmatch(account):
        SubscriptionLogin.objects.filter(credential_id=credential.pk).update(
            available=False
        )
        return "unverified_account"
    if login.account and login.account != account:
        SubscriptionLogin.objects.filter(credential_id=credential.pk).update(
            available=False
        )
        return "wrong_account"
    if login.disconnected_at:
        if not recover or result.get("cli_at", 0) <= login.disconnected_at.timestamp():
            return "needs_recovery"
        login.disconnected_at = None
        login.cleanup_pending = False
        connection_changed(credential)
    login.account = account
    login.available = True
    login.save()
    return "verified"


@transaction.atomic
@sensitive_variables()
def change_login(request, credential_id, action):
    lock_controller()
    credential = get_object_or_404(
        Credential.objects.select_for_update(),
        pk=credential_id,
        kind=Credential.Kind.LOGIN,
    )
    runner, channel = runner_channel(lock=True)
    if credential.revoked_at:
        return credential, {"state": "expired"}, {}
    if runner is None:
        return credential, {"state": "offline"}, {}
    login = SubscriptionLogin.objects.filter(credential_id=credential.pk).first()
    if (
        not permits(
            request.session,
            request.POST.get("grant", ""),
            credential,
            f"subscription-{action}",
            (
                target(credential, runner, login)
                if action in FLOW_ACTIONS and login
                else target(credential, runner)
            ),
        )
        or action in FLOW_ACTIONS
        and not current_attempt(request, credential, runner, login)
    ):
        return credential, {"state": "expired"}, {}
    if (
        action not in {"cancel", "disconnect", "inspect"}
        and Run.objects.filter(state=Run.State.ACTIVE).exists()
    ):
        return credential, {"state": "active"}, {}
    if login is None:
        login = SubscriptionLogin(
            credential_id=credential.pk, provider=credential.provider
        )
    now = timezone.now()
    if action in {"inspect", "recover"}:
        if login.expires_at and login.expires_at > now:
            return credential, {"state": "in_use"}, {}
        return (
            credential,
            {"state": inspect(channel, credential, login, recover=action == "recover")},
            {},
        )
    if action == "cleanup":
        return (
            credential,
            {"state": "disconnected_pending" if login.disconnected_at else "expired"},
            {},
        )
    if action == "disconnect":
        clear_attempt(login)
        login.disconnected_at = now
        login.cleanup_pending = True
        login.cleanup_checked_at = None
        login.available = False
        login.save()
        connection_changed(credential)
        for run in Run.objects.filter(state=Run.State.ACTIVE):
            if credential.pk in snapshot_credential_ids(run.configuration_snapshot):
                record_cancellation_request(run, "Selected subscription disconnected.")
        return credential, {"state": "disconnected_pending"}, {}
    if action == "start":
        if SubscriptionLogin.objects.filter(expires_at__gt=now).exists():
            return credential, {"state": "in_use"}, {}
        login.attempt = uuid4()
        login.cancel_requested = False
        login.session = session_proof(request)
        login.runner, login.runner_proof = runner, runner_proof(runner)
        login.version = credential.secret_version
        login.expires_at = now + timedelta(seconds=LIFETIME)
        login.save()
        connection_changed(credential)
    if action == "cancel":
        login.cancel_requested = True
        login.save(update_fields=["cancel_requested"])
    if login.cancel_requested:
        action = "cancel"
    data = scope(credential, login)
    if action == "submit":
        code = request.POST.get("code", "").strip()
        if credential.provider != "claude" or not CALLBACK.fullmatch(code):
            return (
                credential,
                {"state": "invalid_code"},
                flow_grants(request, credential, runner, login),
            )
        data["code"] = code
    try:
        raw = channel.request(PREFIX + action, data)
    except ValueError:
        if login.expires_at <= timezone.now():
            clear_attempt(login)
            login.save()
            return credential, {"state": "expired"}, {}
        # The original request may have succeeded. Keep its fence and reconcile it.
        return (
            credential,
            {"state": "retry"},
            flow_grants(request, credential, runner, login),
        )
    result = {"state": raw.get("state")}
    if result["state"] == "challenge":
        try:
            result.update(
                challenge(credential.provider, raw.get("url"), raw.get("code", ""))
            )
        except (ValueError, TypeError):
            result = {"state": "failed"}
    if result["state"] in IN_PROGRESS:
        return credential, result, flow_grants(request, credential, runner, login)
    if result["state"] == "connected":
        account = raw.get("account", "")
        if not isinstance(account, str) or not FINGERPRINT.fullmatch(account):
            return (
                credential,
                {"state": "retry"},
                flow_grants(request, credential, runner, login),
            )
        if login.account and account != login.account:
            return credential, {"state": "wrong_account"}, {}
        login.account = account
        login.available = True
        login.disconnected_at = None
        login.cleanup_pending = False
        connection_changed(credential)
    clear_attempt(login)
    login.save()
    return credential, result, {}


def queue_cleanup(credential, before):
    SubscriptionLogin.objects.update_or_create(
        credential_id=credential.pk,
        defaults={
            "provider": credential.provider,
            "disconnected_at": before,
            "cleanup_pending": True,
            "cleanup_checked_at": None,
            "available": False,
            "attempt": None,
            "cancel_requested": False,
            "expires_at": None,
            "session": "",
        },
    )


@transaction.atomic
def cleanup_login(credential_id, before):
    lock_controller()
    login = (
        SubscriptionLogin.objects.select_for_update()
        .filter(
            credential_id=credential_id, disconnected_at=before, cleanup_pending=True
        )
        .first()
    )
    if login is None or login.expires_at and login.expires_at > timezone.now():
        return False
    login.cleanup_checked_at = timezone.now()
    login.save(update_fields=["cleanup_checked_at"])
    _, channel = runner_channel(lock=True)
    if channel is None:
        return False
    try:
        result = channel.request(
            PREFIX + "disconnect",
            {
                "credential_id": credential_id,
                "provider": login.provider,
                "before": before.timestamp(),
                "permanent": not Credential.objects.filter(
                    pk=credential_id, revoked_at__isnull=True
                ).exists(),
                "remove": not Run.objects.filter(state=Run.State.ACTIVE).exists(),
            },
        )
    except ValueError:
        return False
    if result.get("state") != "disconnected":
        return False
    if Credential.all_objects.filter(
        pk=credential_id, deleted_at__isnull=True
    ).exists():
        login.cleanup_pending = False
        login.save(update_fields=["cleanup_pending"])
    else:
        login.delete()
    return True


def retry_cleanup():
    pending = (
        SubscriptionLogin.objects.filter(cleanup_pending=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__lte=timezone.now()))
        .order_by(F("cleanup_checked_at").asc(nulls_first=True), "disconnected_at")
        .first()
    )
    if pending:
        cleanup_login(pending.credential_id, pending.disconnected_at)


@never_cache
@sensitive_variables()
@sensitive_post_parameters()
@require_POST
def credential_login(request, credential_id, action):
    fields = {"csrfmiddlewaretoken", "grant"} | (
        {"code"} if action == "submit" else set()
    )
    if action not in START_ACTIONS | FLOW_ACTIONS or set(request.POST) - fields:
        return HttpResponseBadRequest(
            "Select an available subscription action from Connections."
        )
    credential, result, grants = change_login(request, credential_id, action)
    if result["state"] == "disconnected_pending":
        login = SubscriptionLogin.objects.filter(credential_id=credential.pk).first()
        if (
            login
            and login.disconnected_at
            and cleanup_login(credential.pk, login.disconnected_at)
        ):
            result["state"] = "disconnected"
    state = result["state"]
    response = render(
        request,
        "credentials/login.html",
        {
            "credential": credential,
            "connection_name": present_connection_labels(
                [credential.name], [f"Connection #{credential.pk}"]
            )[0],
            "result": result,
            "grants": grants,
            "message": MESSAGES.get(state, ""),
            "auto_check": state in {"starting", "authorizing"},
        },
    )
    response["Referrer-Policy"] = "same-origin"
    return response
