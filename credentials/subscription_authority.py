from vibearr_runner.login_protocol import FINGERPRINT

from .models import Credential, SubscriptionLogin


SUBSCRIPTION_PROVIDERS = {Credential.Provider.CODEX, Credential.Provider.CLAUDE}


def verified_subscription_owner(login, *, credential_id, provider):
    return bool(
        login
        and login.credential_id == credential_id
        and login.provider == provider
        and provider in SUBSCRIPTION_PROVIDERS
        and login.account_owner
        and not login.disconnected_at
        and FINGERPRINT.fullmatch(login.account)
    )


def subscription_authority(credentials):
    subscriptions = {
        reference: row
        for reference, row in credentials.items()
        if row["kind"] == Credential.Kind.LOGIN and not row["revoked_at"]
    }
    verified = set()
    disconnected = {}
    for login in SubscriptionLogin.objects.filter(credential_id__in=subscriptions):
        reference = login.credential_id
        provider = subscriptions[reference]["provider"]
        if verified_subscription_owner(
            login, credential_id=reference, provider=provider
        ):
            verified.add(reference)
        elif login.provider == provider and login.disconnected_at:
            disconnected[reference] = login.disconnected_at.isoformat()
    return verified, disconnected
